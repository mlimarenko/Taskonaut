"""Opt-in delivery acceptance for CI-on-protected-default-branch-push repositories.

Covers the sealed DefaultBranchPushPolicy contract, its mutual exclusivity with
all-advisory and external decision, the pre-flight proof (protected target,
pinned source and base, unchanged CI config) and the post-merge target push
pipeline proof with full jobs and bridges inventory.
"""

import hashlib
import inspect
import json
import unittest
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.connector_errors import ConnectorError
from app.integrations.gitlab import GitLab
from fastapi import HTTPException
from native.tests.test_reviewed_merge import (
    HEAD,
    MERGE,
    TARGET_BRANCH,
    UPDATED,
    ReviewedDelivery,
    SyntheticGitLab,
)
from sqlalchemy import select

from taskonaut.acceptance import (
    AcceptancePolicy,
    Candidate,
    MergeReceipt,
    ReviewerIdentity,
    ReviewReceipt,
    evaluate_acceptance,
)
from taskonaut.acceptance_contracts import (
    AdvisoryCIPolicy,
    DefaultBranchPushPolicy,
    DeliveryAcceptancePolicy,
    DeliveryCandidatePin,
    DeliverySubject,
    ExternalDecisionPolicy,
)
from taskonaut.acceptance_models import AcceptanceRecord
from taskonaut.acceptance_service import (
    AcceptanceService,
    PushReobservationRequest,
    ReviewOpinion,
    provider_checks,
    same_push_policy,
)
from taskonaut.goal_contracts import EngineeringGoalTerms
from taskonaut.goal_models import Goal, GoalTurn
from taskonaut.models import Session

SHA = "a" * 40
BASE_SHA = "b" * 40
MERGE_SHA = "c" * 40
DIGEST = "d" * 64


def reviewer() -> ReviewerIdentity:
    return ReviewerIdentity(principal_id="agent:reviewer", session_id="reviewer")


def implementer() -> ReviewerIdentity:
    return ReviewerIdentity(principal_id="agent:implementer", session_id="implementer")


def push_policy(**overrides) -> DefaultBranchPushPolicy:
    value = {
        "target_branch": "main",
        "ci_config_path": ".gitlab-ci.yml",
        "base_sha": BASE_SHA,
        "ci_config_digest": DIGEST,
    }
    value.update(overrides)
    return DefaultBranchPushPolicy(**value)


def delivery_subject() -> DeliverySubject:
    return DeliverySubject(
        grant_id="grant",
        origin="https://gitlab.example.com",
        project_id="1",
        iid=7,
        mr_id=14,
        source_branch="feature",
        target_branch="main",
        sha=SHA,
        pipeline_id=1,
        pipeline_source="merge_request_event",
        target_protected=True,
        base_sha=BASE_SHA,
    )


class DefaultBranchPushContractTests(unittest.TestCase):
    def test_sealed_policy_requires_all_fields(self):
        policy = push_policy()
        self.assertEqual(policy.kind, "default_branch_push")
        self.assertEqual(policy.target_branch, "main")
        self.assertEqual(policy.ci_config_path, ".gitlab-ci.yml")
        self.assertEqual(policy.base_sha, BASE_SHA)
        self.assertEqual(policy.ci_config_digest, DIGEST)
        self.assertNotIn("diagnostic_jobs", policy.model_dump())
        self.assertNotIn("deferred_publication_jobs", policy.model_dump())

    def test_selected_names_are_unique_and_disjoint(self):
        with self.assertRaises(ValueError):
            push_policy(diagnostic_jobs=("scan", "scan"))
        with self.assertRaises(ValueError):
            push_policy(diagnostic_jobs=("scan",), deferred_publication_jobs=("scan",))

    def test_manual_check_jobs_round_trip(self):
        names = tuple(f"manual:{index}" for index in range(8))
        policy = push_policy(manual_check_jobs=names)
        dumped = policy.model_dump(mode="json")
        self.assertEqual(dumped["manual_check_jobs"], list(names))
        self.assertEqual(DefaultBranchPushPolicy.model_validate_json(policy.model_dump_json()), policy)

    def test_manual_check_jobs_absent_keeps_prior_policy_identity(self):
        stored = {
            "kind": "default_branch_push",
            "target_branch": "main",
            "ci_config_path": ".gitlab-ci.yml",
            "base_sha": BASE_SHA,
            "ci_config_digest": DIGEST,
        }
        policy = DefaultBranchPushPolicy.model_validate(stored)
        self.assertEqual(policy.model_dump(mode="json"), stored)
        self.assertNotIn("manual_check_jobs", policy.model_dump())
        terms = EngineeringGoalTerms.model_validate({
            "version": 1, "allowed_targets": ["grant:g"], "allowed_effects": ["read", "publish"],
            "deadline": None, "acceptance_phase": "source", "acceptance_policy": {
                "kind": "delivery", "grant_id": "g", "project_id": "1", "target_branch": "main",
                "default_branch_push": stored,
            },
        })
        self.assertEqual(terms.acceptance_policy.default_branch_push.model_dump(mode="json"), stored)
        self.assertNotIn(
            "manual_check_jobs",
            terms.model_dump(mode="json")["acceptance_policy"]["default_branch_push"],
        )

    def test_manual_check_jobs_cardinality_uniqueness_and_exact_names(self):
        eight = tuple(f"job:{index}" for index in range(8))
        self.assertEqual(push_policy(manual_check_jobs=eight).manual_check_jobs, eight)
        self.assertEqual(
            push_policy(manual_check_jobs=("quality check",)).manual_check_jobs,
            ("quality check",),
        )
        for names in (
            (), tuple(f"job:{index}" for index in range(9)), ("scan", "scan"),
            ("",), (" ",), (" scan",), ("scan ",), ("scan\n",),
        ):
            with self.subTest(names=names), self.assertRaises(ValueError):
                push_policy(manual_check_jobs=names)

    def test_manual_check_jobs_conflict_with_other_selected_sets(self):
        with self.assertRaisesRegex(ValueError, "disjoint"):
            push_policy(manual_check_jobs=("scan",), diagnostic_jobs=("scan",))
        with self.assertRaisesRegex(ValueError, "disjoint"):
            push_policy(manual_check_jobs=("publish",), deferred_publication_jobs=("publish",))
        with self.assertRaisesRegex(ValueError, "disjoint"):
            push_policy(
                manual_check_jobs=("scan",), diagnostic_jobs=("build",),
                deferred_publication_jobs=("scan",),
            )

    def test_manual_check_jobs_require_explicit_deploy_effect(self):
        stored = {
            "version": 1, "allowed_targets": ["grant:g"], "allowed_effects": ["read", "publish"],
            "deadline": None, "acceptance_phase": "source", "acceptance_policy": {
                "kind": "delivery", "grant_id": "g", "project_id": "1", "target_branch": "main",
                "default_branch_push": push_policy(manual_check_jobs=("approval",)).model_dump(mode="json"),
            },
        }
        with self.assertRaisesRegex(ValueError, "deploy"):
            EngineeringGoalTerms.model_validate(stored)
        stored["allowed_effects"] = ["read", "deploy"]
        terms = EngineeringGoalTerms.model_validate(stored)
        self.assertEqual(terms.acceptance_policy.default_branch_push.manual_check_jobs, ("approval",))

    def test_reobservation_request_does_not_accept_manual_check_jobs(self):
        with self.assertRaises(ValueError):
            PushReobservationRequest.model_validate({
                "submission_id": "a" * 64, "pipeline_id": 1, "diagnostic_jobs": [],
                "deferred_publication_jobs": [], "consent": True, "manual_check_jobs": ["approval"],
            })

    def test_reobservation_same_policy_keeps_exact_existing_exceptions(self):
        original = push_policy(diagnostic_jobs=("scan",), deferred_publication_jobs=("publish",))
        self.assertTrue(same_push_policy(
            original,
            push_policy(diagnostic_jobs=("scan",), deferred_publication_jobs=("publish",)),
        ))
        self.assertFalse(same_push_policy(
            original,
            push_policy(diagnostic_jobs=("scan", "other"), deferred_publication_jobs=("publish",)),
        ))
        self.assertFalse(same_push_policy(
            original,
            push_policy(diagnostic_jobs=("scan",), deferred_publication_jobs=()),
        ))
        self.assertTrue(same_push_policy(
            push_policy(),
            push_policy(diagnostic_jobs=(), deferred_publication_jobs=()),
        ))

    def test_mutually_exclusive_with_external_decision(self):
        policy = push_policy()
        with self.assertRaisesRegex(ValueError, "mutually exclusive with the external decision path"):
            DeliveryAcceptancePolicy(
                grant_id="g", project_id="1", target_branch="main",
                default_branch_push=policy,
                external_decision=ExternalDecisionPolicy(
                    marker="taskonaut-decision",
                    approvers=[{"user_id": 1, "username": "reviewer"}],
                ),
            )

    def test_mutually_exclusive_with_all_advisory(self):
        policy = push_policy()
        with self.assertRaisesRegex(ValueError, "mutually exclusive with all-advisory CI acceptance"):
            DeliveryAcceptancePolicy(
                grant_id="g", project_id="1", target_branch="main",
                default_branch_push=policy,
                advisory_ci=AdvisoryCIPolicy(),
            )

    def test_compatible_with_host_merge_when_no_other_path(self):
        policy = push_policy()
        terms = DeliveryAcceptancePolicy(
            grant_id="g", project_id="1", target_branch="main",
            default_branch_push=policy,
        )
        self.assertIs(terms.default_branch_push, policy)
        self.assertIsNone(terms.external_decision)
        self.assertIsNone(terms.advisory_ci)

    def test_ci_config_path_is_explicit_not_hardcoded(self):
        custom = push_policy(ci_config_path=".ci/custom-pipeline.yml")
        self.assertEqual(custom.ci_config_path, ".ci/custom-pipeline.yml")

    def test_owner_extra_checks_are_not_silently_discarded(self):
        with self.assertRaisesRegex(ValueError, "cannot move owner-required checks across the merge"):
            EngineeringGoalTerms.model_validate({
                "version": 1, "allowed_targets": ["grant:g"], "allowed_effects": ["read", "publish"],
                "deadline": None, "acceptance_phase": "source", "acceptance_policy": {
                    "kind": "delivery", "grant_id": "g", "project_id": "1", "target_branch": "main",
                    "default_branch_push": push_policy().model_dump(), "extra_required_checks": ["security"],
                },
            })

    def test_absent_pinned_pipeline_requires_opt_in(self):
        pin = DeliveryCandidatePin(iid=7, mr_id=14, sha=SHA, pipeline_id=None)
        with self.assertRaises(ValueError):
            DeliveryAcceptancePolicy(grant_id="g", project_id="1", target_branch="main", pinned_candidate=pin)
        policy = DeliveryAcceptancePolicy(
            grant_id="g", project_id="1", target_branch="main",
            pinned_candidate=pin, default_branch_push=push_policy(),
        )
        self.assertIsNone(policy.pinned_candidate.pipeline_id)


class AcceptanceGapTests(unittest.TestCase):
    def test_evaluate_acceptance_blocks_without_proof(self):
        subject = delivery_subject()
        candidate = Candidate(
            session_id="session", generation=1, phase="source", subject=subject,
        )
        policy = AcceptancePolicy(
            candidate=candidate, implementers=(implementer(),),
            required_checks=("build", "test"),
            required_deliverables=(),
            delivery=DeliveryAcceptancePolicy(
                grant_id="grant", project_id="1", target_branch="main",
                default_branch_push=push_policy(),
            ),
        )
        review = ReviewReceipt(
            receipt_id="review", candidate=candidate, issuer="taskonaut:assigned-review",
            evidence_reference="evidence", reviewer=reviewer(), outcome="accepted",
        )
        # No provider observation / post-merge proof at all.
        decision = evaluate_acceptance(policy, (), trusted_receipts={"review": review})
        self.assertEqual(decision.outcome, "blocked")
        self.assertTrue(any(g.code == "check_missing:build" for g in decision.gaps))

    def test_reviewer_rejection_reports_before_missing_pipeline(self):
        subject = delivery_subject()
        candidate = Candidate(
            session_id="session", generation=1, phase="source", subject=subject,
        )
        policy = AcceptancePolicy(
            candidate=candidate, implementers=(implementer(),),
            required_checks=("pipeline",),
            required_deliverables=(),
            delivery=DeliveryAcceptancePolicy(
                grant_id="grant", project_id="1", target_branch="main",
                default_branch_push=push_policy(),
            ),
        )
        review = ReviewReceipt(
            receipt_id="review", candidate=candidate, issuer="taskonaut:assigned-review",
            evidence_reference="evidence", reviewer=reviewer(), outcome="changes_requested",
        )
        decision = evaluate_acceptance(policy, (), trusted_receipts={"review": review})
        self.assertEqual(decision.outcome, "failed")
        codes = [gap.code for gap in decision.gaps]
        self.assertEqual(codes[0], "review_changes_requested")
        self.assertIn("check_missing:pipeline", codes)
        both = decision.with_gap("external_decision_changes_requested")
        self.assertEqual([gap.code for gap in both.gaps[:2]], [
            "review_changes_requested", "external_decision_changes_requested",
        ])


class SelectedPushChecksTests(unittest.TestCase):
    def setUp(self):
        self.subject = delivery_subject()
        self.candidate = Candidate(session_id="session", generation=1, phase="source", subject=self.subject)
        self.push = push_policy(diagnostic_jobs=("scan",), deferred_publication_jobs=("publish",))
        policy = DeliveryAcceptancePolicy(
            grant_id="grant", project_id="1", target_branch="main", default_branch_push=self.push,
        )
        self.value = SimpleNamespace(candidate=self.candidate, input_id="input", scope=SimpleNamespace(
            turn_id="turn", goal_contract=SimpleNamespace(terms=SimpleNamespace(acceptance_policy=policy)),
        ))
        self.merge = MergeReceipt(
            receipt_id="merge", candidate=self.candidate, issuer="host", evidence_reference="merge",
            grant_id="grant", project_id="1", iid=7, mr_id=14, source_branch="feature",
            target_branch="main", source_sha=SHA, merge_commit_sha=MERGE_SHA, outcome="merged",
        )
        self.observed = {
            "complete": True, "project_id": "1", "sha": MERGE_SHA, "ref": "main", "source": "push",
            "pipeline": {"id": 1, "project_id": "1", "sha": MERGE_SHA, "ref": "main",
                         "source": "push", "status": "success"},
            "jobs": [
                {"id": 1, "name": "build", "stage": "test", "status": "success", "allow_failure": False},
                {"id": 2, "name": "scan", "stage": "test", "status": "failed", "allow_failure": True},
                {"id": 3, "name": "publish", "stage": "deploy", "status": "manual", "allow_failure": True,
                 "started_at": None, "finished_at": None},
            ], "trigger_jobs": [],
        }

    def checks(self):
        return provider_checks(self.value, self.observed, "provider", merge_receipt=self.merge)

    def test_exact_designations_retain_real_states(self):
        checked = self.checks()
        self.assertEqual(set(checked.advisory), {"scan", "publish"})
        self.assertFalse(checked.pending)
        self.assertEqual({r.check: r.state for r in checked.receipts}["scan"], "failed")
        self.assertEqual({r.check: r.state for r in checked.receipts}["publish"], "pending")

    def test_only_specified_states_and_allow_failure_are_advisory(self):
        for index, status in ((1, "manual"), (1, "canceled"), (1, "pending"),
                              (2, "failed"), (2, "canceled"), (2, "pending")):
            with self.subTest(index=index, status=status):
                row = self.observed["jobs"][index]
                previous = row["status"]
                row["status"] = status
                self.assertIn(row["name"], self.checks().required)
                row["status"] = previous
        for index in (1, 2):
            row = self.observed["jobs"][index]
            row["allow_failure"] = False
            self.assertIn(row["name"], self.checks().required)
            row["allow_failure"] = True
        for field in ("started_at", "finished_at"):
            row = self.observed["jobs"][2]
            row[field] = UPDATED
            self.assertIn("publish", self.checks().required)
            del row[field]
            self.assertIn("publish", self.checks().required)
            row[field] = None

    def test_inventory_identity_bridges_and_pipeline_remain_strict(self):
        self.observed["jobs"].pop()
        with self.assertRaisesRegex(ValueError, "selected advisory job"):
            self.checks()
        self.observed["trigger_jobs"] = [{"id": 3, "name": "publish", "stage": "deploy", "status": "manual",
                                          "allow_failure": True, "downstream_pipeline": None}]
        with self.assertRaisesRegex(ValueError, "selected advisory job"):
            self.checks()
        self.observed["trigger_jobs"] = []
        self.observed["jobs"].append({"id": 3, "name": "publish", "stage": "deploy", "status": "success",
                                      "allow_failure": True})
        self.observed["pipeline"]["status"] = "failed"
        checks = self.checks()
        self.assertIn("publish", checks.required)
        self.assertTrue(any(r.state == "failed" and r.check in checks.required for r in checks.receipts))
        self.observed["complete"] = False
        with self.assertRaises(ValueError):
            self.checks()

    def test_unselected_and_downstream_checks_remain_required(self):
        self.observed["jobs"].append({
            "id": 4, "name": "other", "stage": "test", "status": "failed", "allow_failure": True,
        })
        self.observed["trigger_jobs"].append({
            "id": 5, "name": "bridge", "stage": "deploy", "status": "success", "allow_failure": True,
            "downstream_pipeline": {"id": 7, "status": "running"},
        })
        checks = self.checks()
        self.assertIn("other", checks.required)
        self.assertIn("bridge", checks.required)
        self.assertEqual(next(r.state for r in checks.receipts if r.check == "bridge"), "running")
        self.observed["trigger_jobs"][0]["downstream_pipeline"]["status"] = "failed"
        checks = self.checks()
        self.assertEqual(next(r.state for r in checks.receipts if r.check == "bridge"), "failed")


class PreflightTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_gitlab_reads_and_rejects_changed_source_config(self):
        body = b"workflow: rules\n"
        digest = hashlib.sha256(body).hexdigest()
        gitlab = GitLab(None)
        calls = []
        source_body = body

        async def request(method, path, *, credentials, params=None, raw=False):
            calls.append((path, params, raw))
            if path.endswith("/merge_requests/7"):
                return ({"id": 14, "iid": 7, "project_id": 1, "source_project_id": 1,
                         "target_project_id": 1, "state": "opened", "sha": SHA,
                         "diff_refs": {"base_sha": BASE_SHA, "head_sha": SHA},
                         "source_branch": "feature", "target_branch": "main",
                         "web_url": "https://gitlab.example.com/mr/7"}, None)
            if path.endswith("/repository/branches/main"):
                return ({"name": "main", "protected": True, "commit": {"id": BASE_SHA}}, None)
            if path == "/projects/1":
                return ({"id": 1, "default_branch": "main"}, None)
            if "/repository/files/" in path:
                self.assertEqual(raw, "bytes")
                return (body if params["ref"] == BASE_SHA else source_body, None)
            self.fail(path)

        gitlab.request = request

        class Execution:
            async def call(self, operation, *, authorize, recheck):
                return await operation(SimpleNamespace(gitlab=gitlab))

        connections = SimpleNamespace(
            credentials_for_grant=AsyncMock(return_value=object()), execution=Execution(),
        )
        service = object.__new__(AcceptanceService)
        service.database = SimpleNamespace(product_connections=connections)
        policy = DeliveryAcceptancePolicy(
            grant_id="grant", project_id="1", target_branch="main",
            default_branch_push=push_policy(ci_config_digest=digest),
        )
        result = await service.default_branch_push_preflight(
            "submission", object(), delivery_subject(), policy, AsyncMock(),
        )
        self.assertEqual(result["merge_request"]["sha"], SHA)
        self.assertEqual([params["ref"] for path, params, _ in calls if "/repository/files/" in path],
                         [BASE_SHA, SHA])
        source_body = b"changed"
        with self.assertRaises(ConnectorError):
            await service.default_branch_push_preflight(
                "submission", object(), delivery_subject(), policy, AsyncMock(),
            )

    async def test_delivery_subject_retains_absent_pipeline(self):
        service = object.__new__(AcceptanceService)
        subject = delivery_subject()
        service._delivery_facts = AsyncMock(return_value={
            **subject.model_dump(), "state": "opened", "pipeline_id": None,
        })
        policy = DeliveryAcceptancePolicy(
            grant_id="grant", project_id="1", target_branch="main", default_branch_push=push_policy(),
        )
        grant = SimpleNamespace(id="grant", policy={"product": {"base_url": subject.origin}})
        result = await service.delivery_subject(policy, grant, 7, SHA, AsyncMock())
        self.assertIsNone(result.pipeline_id)
        ordinary = DeliveryAcceptancePolicy(grant_id="grant", project_id="1", target_branch="main")
        with self.assertRaisesRegex(PermissionError, "head pipeline"):
            await service.delivery_subject(ordinary, grant, 7, SHA, AsyncMock())


class PushTransport(SyntheticGitLab):
    def __init__(self):
        super().__init__()
        self.push_status = "missing"
        self.push_job_status = None
        self.push_sha = MERGE
        self.put_calls = 0
        self.diff_base = BASE_SHA
        self.diff_head = HEAD
        self.mr_reads = 0
        self.change_diff_at = None
        self.change_diff_on_final_read = False
        self.publish_mr_reads = 0
        self.incomplete = False
        self.extra_push_jobs = []
        self.plays = []
        self.lose_play_response = False

    def merge_request(self):
        return {**super().merge_request(), "head_pipeline": None,
                "diff_refs": {"base_sha": self.diff_base, "head_sha": self.diff_head}}

    async def request(self, method, path, *, params=None, json=None, raw=False, max_bytes=0, credentials=None):
        from urllib.parse import unquote
        path = unquote(path)
        if method == "PUT" and path == "/projects/1/merge_requests/7/merge":
            self.put_calls += 1
        if method == "GET" and path == "/projects/1/merge_requests/7":
            self.mr_reads += 1
            if self.mr_reads == self.change_diff_at:
                self.diff_base = HEAD
            if any(frame.function == "publish" for frame in inspect.stack()):
                # Direct publication reads, not nested preflight identity reads.
                caller = next(frame.function for frame in inspect.stack() if frame.function in {
                    "publish", "delivery_identity",
                })
                if caller == "publish":
                    self.publish_mr_reads += 1
                    if self.change_diff_on_final_read and self.publish_mr_reads == 2:
                        self.diff_base = HEAD
        if method == "GET" and path == "/projects/1":
            return {"id": 1, "default_branch": TARGET_BRANCH}, ""
        if method == "GET" and path == f"/projects/1/repository/branches/{TARGET_BRANCH}":
            return {"name": TARGET_BRANCH, "protected": self.branch_protected,
                    "commit": {"id": BASE_SHA if self.state == "opened" else MERGE}}, ""
        if method == "GET" and path == "/projects/1/repository/files/.gitlab-ci.yml/raw":
            return b"config", ""
        if method == "GET" and path == f"/projects/1/repository/commits/{TARGET_BRANCH}":
            return {"id": MERGE}, ""
        if path.startswith("/projects/1/jobs/"):
            job_id = int(path.split("/")[4])
            job = next(item for item in self.extra_push_jobs if item["id"] == job_id)
            if method == "POST" and path == f"/projects/1/jobs/{job_id}/play":
                self.plays.append(job_id)
                job["status"] = "pending"
                if self.lose_play_response:
                    raise ConnectorError("Lost acknowledgement", dispatched=True)
            elif method != "GET" or path != f"/projects/1/jobs/{job_id}":
                raise AssertionError((method, path))
            return {**job, "ref": TARGET_BRANCH, "commit": {"id": MERGE},
                    "web_url": f"https://gitlab.example/group/project/-/jobs/{job_id}"}, ""
        if method == "GET" and path.startswith("/projects/1/pipelines"):
            pipeline = {"id": 23, "project_id": 1, "sha": self.push_sha, "ref": TARGET_BRANCH,
                        "source": "push", "status": self.push_status,
                        "web_url": "https://gitlab.example/p/23", "updated_at": UPDATED}
            if path == "/projects/1/pipelines":
                return ([] if self.push_status == "missing" else [pipeline]), ""
            if path == "/projects/1/pipelines/23":
                return pipeline, ""
            if path == "/projects/1/pipelines/23/jobs":
                if self.incomplete:
                    return [], None
                return [{"id": 4, "name": "build", "stage": "test",
                         "status": self.push_job_status or self.push_status,
                         "allow_failure": False, "started_at": UPDATED, "finished_at": UPDATED,
                         "pipeline": {"id": 23, "project_id": 1, "sha": MERGE, "ref": TARGET_BRANCH}},
                        *self.extra_push_jobs], ""
            if path == "/projects/1/pipelines/23/trigger_jobs":
                return [], ""
        return await super().request(method, path, params=params, json=json, raw=raw, credentials=credentials)


class PushDeliveryTests(ReviewedDelivery):
    async def asyncSetUp(self):
        await self.initialize_delivery()
        self.transport = PushTransport()
        self.connections.connectors.gitlab.transport = self.transport
        self.policy = DeliveryAcceptancePolicy(
            grant_id="grant", project_id="1", target_branch=TARGET_BRANCH,
            default_branch_push=DefaultBranchPushPolicy(
                target_branch=TARGET_BRANCH, base_sha=BASE_SHA, ci_config_path=".gitlab-ci.yml",
                ci_config_digest=hashlib.sha256(b"config").hexdigest(),
            ),
        )
        self.terms = self.terms.model_copy(update={"acceptance_policy": self.policy, "deadline": None})
        self.snapshot = self.snapshot.model_copy(update={"terms": self.terms})
        self.scope.goal_contract = self.snapshot
        async with self.database.sessions.begin() as db:
            goal = await db.get(Goal, "session")
            goal.contract_terms = self.security.seal(self.terms.model_dump_json())
            binding = await db.get(GoalTurn, "turn")
            binding.contract_snapshot = self.security.seal(self.snapshot.model_dump_json())

    async def test_merge_once_then_observe_until_success(self):
        submission_id = await self.prepare_reviewed_delivery()
        for status in ("missing", "pending", "running"):
            self.transport.push_status = status
            self.assertFalse(await self.service.advance(submission_id), status)
            self.assertEqual(self.transport.put_calls, 1)
            async with self.database.sessions() as db:
                self.assertIsNone(await self.service.final(db, submission_id))
        self.transport.push_status = "success"
        self.assertTrue(await self.service.advance(submission_id))
        self.assertEqual(self.transport.put_calls, 1)
        async with self.database.sessions() as db:
            decision = await self.service.final(db, submission_id)
            providers = list(await db.scalars(select(AcceptanceRecord).where(
                AcceptanceRecord.submission_id == submission_id, AcceptanceRecord.kind == "provider",
            )))
            observations = [json.loads(await self.service.objects.get(p.object_id))["observation"] for p in providers]
            observed = next(o for o in observations if o["pipeline"]["status"] == "success")
            self.assertEqual((observed["sha"], observed["ref"], observed["source"]), (MERGE, TARGET_BRANCH, "push"))
            self.assertEqual((observed["pipeline"]["id"], observed["pipeline"]["status"]), (23, "success"))
            self.assertEqual((observed["jobs"][0]["id"], observed["trigger_jobs"]), (4, []))
        self.assertTrue(decision.accepted, decision.gaps)
        self.assertTrue(await self.service.advance(submission_id))
        self.assertEqual(self.transport.put_calls, 1)

    async def configure_checks(self, **names):
        push = self.policy.default_branch_push.model_copy(update=names)
        self.policy = self.policy.model_copy(update={"default_branch_push": push})
        effects = self.terms.allowed_effects
        if "manual_check_jobs" in names:
            effects += ("deploy",)
        self.terms = self.terms.model_copy(update={"acceptance_policy": self.policy, "allowed_effects": effects})
        self.snapshot = self.snapshot.model_copy(update={"terms": self.terms})
        self.scope.goal_contract = self.snapshot
        async with self.database.sessions.begin() as db:
            (await db.get(Goal, "session")).contract_terms = self.security.seal(self.terms.model_dump_json())
            (await db.get(GoalTurn, "turn")).contract_snapshot = self.security.seal(self.snapshot.model_dump_json())

    async def prepare_manual_checks(self, *names):
        await self.configure_checks(manual_check_jobs=names, deferred_publication_jobs=("publish",))
        self.transport.push_status = "success"
        self.transport.extra_push_jobs = [
            {"id": index, "name": name, "stage": "test", "status": "manual", "allow_failure": True,
             "started_at": None, "finished_at": None,
             "pipeline": {"id": 23, "project_id": 1, "sha": MERGE, "ref": TARGET_BRANCH}}
            for index, name in enumerate((*names, "publish"), start=5)
        ]
        return await self.prepare_reviewed_delivery()

    async def test_manual_checks_require_fresh_success_and_never_play_publication(self):
        submission = await self.prepare_manual_checks("unit", "browser")
        first, second, publication = self.transport.extra_push_jobs
        self.transport.push_status = "running"
        self.assertFalse(await self.service.advance(submission))
        self.assertEqual(self.transport.plays, [])
        self.transport.push_status = "success"
        for expected, job in (([5], first), ([5, 6], second)):
            self.assertFalse(await self.service.advance(submission))
            self.assertEqual(self.transport.plays, expected)
            self.assertEqual(job["status"], "pending")
            self.transport.push_job_status = "success"
            self.transport.push_status = "manual"
            self.assertFalse(await self.service.advance(submission))
            job["status"] = "running"
            self.assertFalse(await self.service.advance(submission))
            self.transport.push_status = "success"
            self.assertEqual(self.transport.plays, expected)
            job.update(status="success", started_at=UPDATED, finished_at=UPDATED)
        self.assertTrue(await self.service.advance(submission))
        async with self.database.sessions() as db:
            self.assertTrue((await self.service.final(db, submission)).accepted)
        self.assertEqual(publication["status"], "manual")
        self.assertEqual(self.transport.plays, [5, 6])
        self.assertEqual(self.transport.put_calls, 1)

    async def test_manual_check_replacement_after_dispatch_cannot_pass(self):
        submission = await self.prepare_manual_checks("browser")
        self.assertFalse(await self.service.advance(submission))
        self.transport.extra_push_jobs[0].update(id=42, status="success")
        self.assertTrue(await self.service.advance(submission))
        async with self.database.sessions() as db:
            self.assertFalse((await self.service.final(db, submission)).accepted)
        self.assertEqual(self.transport.plays, [5])

    async def test_running_check_on_manual_pipeline_waits_only_inside_push_window(self):
        submission = await self.prepare_manual_checks("browser")
        self.transport.push_job_status = "success"
        self.transport.push_status = "manual"
        self.transport.extra_push_jobs[0].update(status="running", started_at=UPDATED)
        self.assertFalse(await self.service.advance(submission))
        with patch("taskonaut.acceptance_service.DEFAULT_PUSH_OBSERVATION_WINDOW", timedelta(0)):
            self.assertTrue(await self.service.advance(submission))
        async with self.database.sessions() as db:
            self.assertFalse((await self.service.final(db, submission)).accepted)
        self.assertEqual(self.transport.plays, [])
        self.assertEqual(self.transport.put_calls, 1)

    async def test_manual_check_refuses_new_audience_before_merge(self):
        submission = await self.prepare_manual_checks("browser")
        async with self.database.sessions.begin() as db:
            (await db.get(Session, "session")).visibility = "shared"
        self.assertTrue(await self.service.advance(submission))
        self.assertEqual(self.transport.put_calls, 0)
        self.assertEqual(self.transport.plays, [])

    async def test_manual_check_requires_writable_permitted_grant_and_host(self):
        await self.configure_checks(manual_check_jobs=("browser",))
        goals = self.database.goals
        grant, = self.scope.grants
        goals.bind_targets(self.terms, self.scope.session_id, [grant])
        for forbidden in (
            replace(grant, read_only=True),
            replace(grant, policy={**grant.policy, "excluded_tools": ["gitlab_play_push_job"]}),
        ):
            with self.assertRaisesRegex(HTTPException, "push checks"):
                goals.bind_targets(self.terms, self.scope.session_id, [forbidden])
        with self.assertRaisesRegex(PermissionError, "host continuation"):
            goals.authorize_tool(
                self.scope, "gitlab_play_push_job", {"project_id": "1"}, [grant], grant_id=grant.id,
            )

    async def test_failed_required_job_prevents_manual_check(self):
        submission = await self.prepare_manual_checks("browser")
        self.transport.push_job_status = "failed"
        self.assertTrue(await self.service.advance(submission))
        self.assertEqual(self.transport.plays, [])
        async with self.database.sessions() as db:
            self.assertFalse((await self.service.final(db, submission)).accepted)

    async def test_manual_check_failure_is_required_even_if_provider_allows_failure(self):
        submission = await self.prepare_manual_checks("unit", "browser")
        self.assertFalse(await self.service.advance(submission))
        self.transport.extra_push_jobs[0].update(status="failed", started_at=UPDATED, finished_at=UPDATED)
        self.assertTrue(await self.service.advance(submission))
        self.assertEqual(self.transport.plays, [5])
        async with self.database.sessions() as db:
            self.assertFalse((await self.service.final(db, submission)).accepted)

    async def test_unknown_manual_check_never_repeats_or_accepts(self):
        submission = await self.prepare_manual_checks("browser")
        self.transport.lose_play_response = True
        self.assertTrue(await self.service.advance(submission))
        self.transport.extra_push_jobs[0]["status"] = "manual"
        self.assertTrue(await self.service.advance(submission))
        async with self.database.sessions() as db:
            self.assertFalse((await self.service.final(db, submission)).accepted)
        self.assertEqual(self.transport.plays, [5])
        self.assertEqual(self.transport.put_calls, 1)

    async def test_selected_diagnostic_and_unstarted_publication_accept_source(self):
        await self.configure_checks(diagnostic_jobs=("scan",), deferred_publication_jobs=("publish",))
        pipeline = {"id": 23, "project_id": 1, "sha": MERGE, "ref": TARGET_BRANCH}
        self.transport.extra_push_jobs = [
            {"id": 5, "name": "scan", "stage": "test", "status": "failed", "allow_failure": True,
             "started_at": UPDATED, "finished_at": UPDATED, "pipeline": pipeline},
            {"id": 6, "name": "publish", "stage": "deploy", "status": "manual", "allow_failure": True,
             "started_at": None, "finished_at": None, "pipeline": pipeline},
        ]
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.push_status = "success"
        self.assertTrue(await self.service.advance(submission_id))
        async with self.database.sessions() as db:
            decision = await self.service.final(db, submission_id)
        self.assertTrue(decision.accepted, decision.gaps)
        self.assertTrue(any("scan" in str(item) and "failed" in str(item) for item in decision.advisories))

    async def test_failed_push_is_retained_and_settled_failed(self):
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.push_status = "failed"
        self.assertTrue(await self.service.advance(submission_id))
        self.assertEqual(self.transport.put_calls, 1)
        async with self.database.sessions() as db:
            decision = await self.service.final(db, submission_id)
            providers = list(await db.scalars(select(AcceptanceRecord).where(
                AcceptanceRecord.submission_id == submission_id, AcceptanceRecord.kind == "provider",
            )))
            self.assertEqual(len(providers), 1)
            observed = json.loads(await self.service.objects.get(providers[0].object_id))["observation"]
            self.assertEqual(observed["pipeline"]["status"], "failed")
        self.assertFalse(decision.accepted)
        self.assertEqual(decision.outcome, "failed")
        self.assertTrue(await self.service.advance(submission_id))
        self.assertEqual(self.transport.put_calls, 1)

    async def test_terminal_manual_job_retains_evidence_and_blocks(self):
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.push_status = "success"
        self.transport.push_job_status = "manual"
        self.assertTrue(await self.service.advance(submission_id))
        async with self.database.sessions() as db:
            decision = await self.service.final(db, submission_id)
            providers = list(await db.scalars(select(AcceptanceRecord).where(
                AcceptanceRecord.submission_id == submission_id, AcceptanceRecord.kind == "provider",
            )))
            observed = json.loads(await self.service.objects.get(providers[0].object_id))["observation"]
        self.assertEqual(observed["jobs"][0]["status"], "manual")
        self.assertFalse(decision.accepted)
        self.assertIn("delivery_push_manual_check", [gap.code for gap in decision.gaps])
        self.assertTrue(await self.service.advance(submission_id))
        self.assertEqual(self.transport.put_calls, 1)

    async def test_complete_pending_observation_expires_without_repeat_merge(self):
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.push_status = "success"
        self.transport.push_job_status = "pending"
        self.assertFalse(await self.service.advance(submission_id))
        with patch("taskonaut.acceptance_service.DEFAULT_PUSH_OBSERVATION_WINDOW", timedelta(0)):
            self.assertTrue(await self.service.advance(submission_id))
        async with self.database.sessions() as db:
            decision = await self.service.final(db, submission_id)
            providers = list(await db.scalars(select(AcceptanceRecord).where(
                AcceptanceRecord.submission_id == submission_id, AcceptanceRecord.kind == "provider",
            )))
            observations = [json.loads(await self.service.objects.get(record.object_id))["observation"]
                            for record in providers]
            self.assertTrue(any(item["pipeline"]["status"] == "success"
                                and item["jobs"][0]["status"] == "pending" for item in observations))
        self.assertFalse(decision.accepted)
        self.assertIn("delivery_push_checks_unfinished", [gap.code for gap in decision.gaps])
        self.assertTrue(await self.service.advance(submission_id))
        self.assertEqual(self.transport.put_calls, 1)

    async def test_rejected_review_never_merges(self):
        submission_id = await self.submit()
        reviewer_scope = await self.open_review(submission_id)
        await self.read_review_file(reviewer_scope)
        await self.finish_review(reviewer_scope, ReviewOpinion(outcome="changes_requested", reason="repair needed"))
        with patch.object(self.database.goals, "block_acceptance", wraps=self.database.goals.block_acceptance) as blocked:
            await self.service.advance(submission_id)
        self.assertFalse(blocked.called, blocked.call_args)
        self.assertEqual(self.transport.put_calls, 0)
        async with self.database.sessions() as db:
            decision = await self.service.final(db, submission_id)
            review_records = list(await db.scalars(select(AcceptanceRecord).where(
                AcceptanceRecord.submission_id == submission_id, AcceptanceRecord.kind == "review",
            )))
            review = json.loads(await self.service.objects.get(review_records[0].object_id))
        self.assertEqual(review["receipt"]["outcome"], "changes_requested")
        self.assertEqual(decision.outcome, "failed")
        self.assertIn("review_changes_requested", [gap.code for gap in decision.gaps])

    async def test_missing_pipeline_exits_after_bounded_window_without_deadline(self):
        submission_id = await self.prepare_reviewed_delivery()
        with patch("taskonaut.acceptance_service.DEFAULT_PUSH_OBSERVATION_WINDOW", timedelta(0)), \
                patch.object(self.database.goals, "block_acceptance", wraps=self.database.goals.block_acceptance) as blocked:
            self.assertTrue(await self.service.advance(submission_id))
        self.assertFalse(blocked.called, blocked.call_args)
        self.assertEqual(self.transport.put_calls, 1)
        async with self.database.sessions() as db:
            decision = await self.service.final(db, submission_id)
            evidence = list(await db.scalars(select(AcceptanceRecord).where(
                AcceptanceRecord.submission_id == submission_id, AcceptanceRecord.kind == "delivery_push",
            )))
            retained = json.loads(await self.service.objects.get(evidence[0].object_id))
        self.assertIn("delivery_push_observation_unavailable", [gap.code for gap in decision.gaps])
        self.assertEqual((retained["state"], retained["merge_sha"], retained["source"]),
                         ("unavailable", MERGE, "push"))
        self.assertTrue(await self.service.advance(submission_id))
        self.assertEqual(self.transport.put_calls, 1)

    async def test_incomplete_inventory_exits_after_bounded_window(self):
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.push_status = "success"
        self.transport.incomplete = True
        with patch("taskonaut.acceptance_service.DEFAULT_PUSH_OBSERVATION_WINDOW", timedelta(0)):
            self.assertTrue(await self.service.advance(submission_id))
        async with self.database.sessions() as db:
            decision = await self.service.final(db, submission_id)
        self.assertIn("delivery_push_observation_unavailable", [gap.code for gap in decision.gaps])
        self.assertEqual(self.transport.put_calls, 1)

    async def test_wrong_diff_base_or_head_refuses_merge(self):
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.diff_head = "e" * 40
        await self.service.advance(submission_id)
        self.assertEqual(self.transport.put_calls, 0)

    async def test_wrong_diff_base_refuses_merge(self):
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.diff_base = "e" * 40
        await self.service.advance(submission_id)
        self.assertEqual(self.transport.put_calls, 0)

    async def test_diff_change_at_final_reread_refuses_merge(self):
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.change_diff_on_final_read = True
        await self.service.advance(submission_id)
        self.assertEqual(self.transport.publish_mr_reads, 2)
        self.assertEqual(self.transport.put_calls, 0)

    async def test_unacknowledged_merge_is_not_repeated_or_accepted(self):
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.lose_put_response = True
        self.transport.push_status = "success"
        await self.service.advance(submission_id)
        await self.service.advance(submission_id)
        self.assertEqual(self.transport.put_calls, 1)
        async with self.database.sessions() as db:
            decision = await self.service.final(db, submission_id)
        self.assertFalse(decision.accepted)

    async def test_changed_pipeline_identity_never_accepts_or_repeats_merge(self):
        submission_id = await self.prepare_reviewed_delivery()
        self.transport.push_status = "success"
        self.transport.push_sha = HEAD
        self.assertFalse(await self.service.advance(submission_id))
        self.assertFalse(await self.service.advance(submission_id))
        self.assertEqual(self.transport.put_calls, 1)

    async def test_saved_acknowledgement_recovers_without_second_put(self):
        submission_id = await self.prepare_reviewed_delivery()
        original = self.service.record
        first = True

        async def record(db, sid, kind, key, value):
            nonlocal first
            if kind == "merge" and first:
                first = False
                return None
            return await original(db, sid, kind, key, value)

        with patch.object(self.service, "record", new=record):
            await self.service.merge_delivery(submission_id)
        self.assertEqual(self.transport.put_calls, 1)
        self.transport.push_status = "success"
        self.assertTrue(await self.service.advance(submission_id))
        self.assertEqual(self.transport.put_calls, 1)
        async with self.database.sessions() as db:
            decision = await self.service.final(db, submission_id)
        self.assertTrue(decision.accepted, decision.gaps)
