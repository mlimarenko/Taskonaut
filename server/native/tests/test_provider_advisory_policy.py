"""Only required provider checks can hold or reject a Git candidate."""

import unittest
from types import SimpleNamespace

from taskonaut.acceptance import AcceptancePolicy, Candidate, ReviewerIdentity, evaluate_acceptance
from taskonaut.acceptance_contracts import (
    DeliveryAcceptancePolicy,
    DeliverySubject,
    GitAcceptancePolicy,
    GitSubject,
)
from taskonaut.acceptance_service import delivery_merge_args, provider_checks

SHA = "a" * 40


def submission(phase="source"):
    policy = GitAcceptancePolicy(grant_id="grant", project_id="1", ref="main", pipeline_source="push")
    return SimpleNamespace(
        candidate=Candidate(
            session_id="session", generation=1, phase=phase,
            subject=GitSubject(origin="https://gitlab.example", project_id="1", sha=SHA),
        ),
        scope=SimpleNamespace(
            turn_id="turn",
            goal_contract=SimpleNamespace(terms=SimpleNamespace(acceptance_policy=policy)),
        ),
        input_id="input",
    )


def observation(status="running", jobs=(), complete=True):
    return {
        "complete": complete, "project_id": "1", "sha": SHA, "ref": "main", "source": "push",
        "pipeline": {"id": 7, "project_id": "1", "sha": SHA, "ref": "main", "source": "push", "status": status},
        "jobs": list(jobs), "trigger_jobs": [],
    }


def job(identifier, name, status, *, allow_failure=False, stage="test", **extra):
    return {
        "id": identifier, "name": name, "status": status, "allow_failure": allow_failure,
        "stage": stage, **extra,
    }


def delivery_comparison(*, state, checks=(), degraded=()):
    value = submission()
    policy = DeliveryAcceptancePolicy.model_validate({
        "grant_id": "grant", "project_id": "1", "target_branch": "main",
        "external_decision": {"approvers": [{"user_id": 1, "username": "maintainer"}]},
    })
    subject = DeliverySubject(
        grant_id="grant", origin="https://gitlab.example", project_id="1", iid=3, mr_id=8,
        source_branch="taskonaut/candidate", target_branch="main", sha=SHA, pipeline_id=7,
        pipeline_source="merge_request_event", target_protected=True, base_sha="b" * 40,
    )
    value.candidate = value.candidate.model_copy(update={"subject": subject})
    value.scope.goal_contract.terms.acceptance_policy = policy
    observed = observation("failed", [job(1, "tests", "success"), job(2, "scan", "failed")])
    ids = {"ref": "refs/merge-requests/3/head", "source": "merge_request_event"}
    observed.update(ids)
    observed["pipeline"].update(ids)
    observed["comparison"] = {
        "base_sha": subject.base_sha, "base_pipeline_id": 4, "state": state,
        "checks": list(checks), "degraded": list(degraded),
    }
    return value, policy, observed


class ProviderAdvisoryPolicyTests(unittest.TestCase):
    def test_running_advisory_does_not_hold_a_complete_candidate(self):
        checks = provider_checks(submission(), observation("running", [
            job(1, "server:fast", "success"),
            job(2, "quality", "running", allow_failure=True),
        ]), "pipeline")
        self.assertEqual((checks.required, checks.advisory, checks.pending),
                         (("server:fast",), ("quality",), False))

    def test_failed_advisory_does_not_reject_a_complete_candidate(self):
        checks = provider_checks(submission(), observation("failed", [
            job(1, "server:fast", "success"),
            job(2, "quality", "failed", allow_failure=True),
        ]), "pipeline")
        self.assertFalse(checks.pending)
        self.assertIn("quality", checks.advisory)

    def test_required_pending_check_still_waits(self):
        checks = provider_checks(submission(), observation("running", [
            job(1, "server:fast", "success"),
            job(2, "server:test", "running"),
        ]), "pipeline")
        self.assertTrue(checks.pending)

    def test_required_failure_is_returned_and_blocks_the_decision(self):
        checks = provider_checks(submission(), observation("failed", [
            job(1, "server:fast", "success"),
            job(2, "server:test", "failed"),
        ]), "pipeline")
        self.assertFalse(checks.pending)
        self.assertEqual({receipt.check: receipt.state for receipt in checks.receipts},
                         {"server:fast": "success", "server:test": "failed"})

    def test_source_acceptance_can_stop_before_an_untouched_release(self):
        checks = provider_checks(submission(), observation("manual", [
            job(1, "server:fast", "success"),
            job(2, "deploy:prod", "manual", stage="release", started_at=None, finished_at=None),
        ]), "pipeline")
        self.assertFalse(checks.pending)
        self.assertIn("deploy:prod", checks.advisory)

    def test_incomplete_or_mismatched_observation_still_fails_closed(self):
        with self.assertRaises(ValueError):
            provider_checks(submission(), observation(complete=False, jobs=[job(1, "server:fast", "success")]), "p")
        with self.assertRaises(ValueError):
            provider_checks(submission(), {**observation("success"), "sha": "b" * 40, "jobs": [
                job(1, "server:fast", "success"),
            ]}, "p")

    def test_absent_owner_required_check_is_not_ignored(self):
        value = submission()
        value.scope.goal_contract.terms.acceptance_policy = GitAcceptancePolicy(
            grant_id="grant", project_id="1", ref="main", pipeline_source="push",
            extra_required_checks=("security:scan",),
        )
        with self.assertRaises(ValueError):
            provider_checks(value, observation("success", [job(1, "server:fast", "success")]), "p")

    def test_delivery_keeps_a_proven_preexisting_failure_red(self):
        value, delivery, observed = delivery_comparison(state="unchanged_failures", degraded=("scan",))
        checks = provider_checks(value, observed, "p")
        scan = next(item for item in checks.receipts if item.check == "scan")
        self.assertEqual((scan.state, scan.baseline_pipeline_id), ("failed", 4))
        self.assertTrue(scan.meets_requirement(value.candidate.subject))
        policy = AcceptancePolicy(
            candidate=value.candidate, required_checks=checks.required, advisory_checks=checks.advisory,
            implementers=(ReviewerIdentity(principal_id="actor", session_id="session"),),
            delivery=delivery, external_decision=delivery.external_decision,
        )
        receipts = {item.receipt_id: item for item in checks.receipts}
        decision = evaluate_acceptance(policy, tuple(receipts), trusted_receipts=receipts)
        self.assertNotIn("check_not_successful:scan:failed", {gap.code for gap in decision.gaps})
        self.assertIn("check_not_successful:scan:failed", decision.advisories)
        result = next(item for item in decision.required_checks if item.name == "scan")
        self.assertEqual((result.state, result.baseline_pipeline_id), ("failed", 4))

    def test_delivery_rejects_an_advisory_regression_and_wrong_baseline(self):
        value, _, observed = delivery_comparison(state="regression", checks=("scan",))
        observed["jobs"][1]["allow_failure"] = True
        with self.assertRaisesRegex(PermissionError, "non-regressing"):
            provider_checks(value, observed, "p")
        observed["comparison"].update(state="unchanged_failures", checks=[], degraded=["scan"], base_sha="c" * 40)
        with self.assertRaisesRegex(PermissionError, "head and base"):
            provider_checks(value, observed, "p")

    def delivery_observation(self, *, jobs=(), bridges=(), status="success", complete=True,
                             pipeline_id=7, sha=SHA):
        ref, source = "refs/merge-requests/3/head", "merge_request_event"
        return {
            "complete": complete, "project_id": "1", "sha": sha, "ref": ref, "source": source,
            "pipeline": {"id": pipeline_id, "project_id": "1", "sha": sha, "ref": ref,
                         "source": source, "status": status},
            "jobs": list(jobs), "trigger_jobs": list(bridges),
        }

    def delivery_submission(self, *, advisory_ci=True, base_sha=None, external=None,
                            pipeline_source="merge_request_event", extra_required_checks=()):
        value = submission()
        data = {
            "grant_id": "grant", "project_id": "1", "target_branch": "main",
            "pipeline_source": pipeline_source,
            "extra_required_checks": list(extra_required_checks),
        }
        if advisory_ci:
            data["advisory_ci"] = {"kind": "all_advisory"}
        if external is not None:
            data["external_decision"] = external
        policy = DeliveryAcceptancePolicy.model_validate(data)
        subject = DeliverySubject(
            grant_id="grant", origin="https://gitlab.example", project_id="1", iid=3, mr_id=8,
            source_branch="taskonaut/candidate", target_branch="main", sha=SHA, pipeline_id=7,
            pipeline_source=pipeline_source, target_protected=True, base_sha=base_sha,
        )
        value.candidate = value.candidate.model_copy(update={"subject": subject})
        value.scope.goal_contract.terms.acceptance_policy = policy
        return value, policy, subject

    def test_opt_in_all_advisory_pipeline_requires_a_pipeline_status_fact(self):
        value, _policy, subject = self.delivery_submission()
        observed = self.delivery_observation(jobs=[
            job(1, "lint", "success", allow_failure=True),
            job(2, "tests", "success", allow_failure=True),
        ], bridges=[{**job(3, "report", "success", allow_failure=True),
                     "downstream_pipeline": None}])
        checks = provider_checks(value, observed, "pipeline")
        self.assertEqual((checks.required, checks.advisory, checks.pending),
                         (("pipeline",), ("lint", "report", "tests"), False))
        self.assertTrue(checks.ready(subject))
        receipts = {item.check: item for item in checks.receipts}
        self.assertEqual((receipts["pipeline"].state, receipts["pipeline"].issuer,
                          receipts["pipeline"].evidence_reference),
                         ("success", "taskonaut:gitlab-observer", "pipeline"))
        self.assertEqual((receipts["lint"].state, receipts["tests"].state), ("success", "success"))

    def test_opt_in_retains_failed_advisory_status_and_confirmed_baseline(self):
        value, policy, subject = self.delivery_submission(base_sha="b" * 40)
        observed = self.delivery_observation(jobs=[
            job(1, "tests", "success", allow_failure=True),
            job(2, "scan", "failed", allow_failure=True),
        ])
        observed["comparison"] = {
            "base_sha": subject.base_sha, "base_pipeline_id": 4,
            "state": "unchanged_failures", "checks": [], "degraded": ["scan"],
        }
        checks = provider_checks(value, observed, "p")
        self.assertEqual((checks.required, checks.advisory), (("pipeline",), ("scan", "tests")))
        receipts = {item.receipt_id: item for item in checks.receipts}
        by_check = {item.check: item for item in checks.receipts}
        self.assertEqual(by_check["scan"].state, "failed")
        policy_view = AcceptancePolicy(
            candidate=value.candidate, required_checks=checks.required, advisory_checks=checks.advisory,
            implementers=(ReviewerIdentity(principal_id="actor", session_id="session"),),
            delivery=policy,
        )
        decision = evaluate_acceptance(policy_view, tuple(receipts), trusted_receipts=receipts)
        self.assertNotIn("check_not_successful:scan:failed", {gap.code for gap in decision.gaps})
        self.assertIn("check_not_successful:scan:failed", decision.advisories)
        self.assertEqual([(item.name, item.state) for item in decision.required_checks],
                         [("pipeline", "success")])

    def test_opt_in_absent_keeps_strict_all_advisory_rejection(self):
        value, _, _ = self.delivery_submission(advisory_ci=False)
        observed = self.delivery_observation(jobs=[
            job(1, "lint", "success", allow_failure=True),
        ])
        with self.assertRaisesRegex(PermissionError, "no effective required check"):
            provider_checks(value, observed, "p")

    def test_opt_in_rejects_empty_or_incomplete_jobs_and_bridges(self):
        value, _, _ = self.delivery_submission()
        with self.assertRaisesRegex(PermissionError, "no provider checks"):
            provider_checks(value, self.delivery_observation(), "p")
        with self.assertRaises(ValueError):
            provider_checks(value, self.delivery_observation(complete=False, jobs=[
                job(1, "lint", "success", allow_failure=True),
            ]), "p")
        observed = self.delivery_observation(jobs=[job(1, "lint", "success", allow_failure=True)])
        del observed["trigger_jobs"]
        with self.assertRaisesRegex(PermissionError, "coverage is unavailable"):
            provider_checks(value, observed, "p")
        observed = self.delivery_observation(jobs=[job(1, "lint", "success", allow_failure=True)],
                                             bridges=[{**job(2, "report", "success", allow_failure=True),
                                                       "downstream_pipeline": None}])
        del observed["trigger_jobs"][0]["downstream_pipeline"]
        with self.assertRaisesRegex(ValueError, "downstream coverage is unavailable"):
            provider_checks(value, observed, "p")

    def test_opt_in_rejects_pipeline_id_sha_and_non_mr_pipeline_mismatch(self):
        value, _, _ = self.delivery_submission()
        jobs = [job(1, "lint", "success", allow_failure=True)]
        with self.assertRaisesRegex(PermissionError, "pinned delivery head pipeline"):
            provider_checks(value, self.delivery_observation(pipeline_id=8, jobs=jobs), "p")
        with self.assertRaisesRegex(ValueError, "does not match"):
            provider_checks(value, self.delivery_observation(sha="c" * 40, jobs=jobs), "p")
        mismatched_job = {**job(1, "lint", "success", allow_failure=True), "sha": "c" * 40}
        with self.assertRaisesRegex(ValueError, "identity mismatch"):
            provider_checks(value, self.delivery_observation(jobs=[mismatched_job]), "p")
        no_pipeline = self.delivery_observation(jobs=jobs)
        no_pipeline["pipeline"] = None
        with self.assertRaisesRegex(PermissionError, "No applicable exact-SHA pipeline"):
            provider_checks(value, no_pipeline, "p")
        with self.assertRaises(ValueError):
            self.delivery_submission(pipeline_source="push")

    def test_opt_in_rejects_unconfirmed_advisory_regression(self):
        value, _, _ = self.delivery_submission()
        jobs = [
            job(1, "tests", "success", allow_failure=True),
            job(2, "scan", "failed", allow_failure=True),
        ]
        with self.assertRaisesRegex(PermissionError, "confirmed non-regression"):
            provider_checks(value, self.delivery_observation(jobs=jobs), "p")
        value, _, subject = self.delivery_submission(base_sha="b" * 40)
        with self.assertRaises(ValueError):
            provider_checks(value, self.delivery_observation(jobs=jobs), "p")
        observed = self.delivery_observation(jobs=jobs)
        observed["comparison"] = {
            "base_sha": subject.base_sha, "base_pipeline_id": 4,
            "state": "regression", "checks": ["scan"], "degraded": [],
        }
        with self.assertRaisesRegex(PermissionError, "non-regressing"):
            provider_checks(value, observed, "p")

    def test_delivery_merge_args_stays_pinned_identity_without_relaxation_flag(self):
        from app.integrations.gitlab import Merge
        from pydantic import ValidationError

        _, policy, subject = self.delivery_submission()
        args = delivery_merge_args(subject, policy)
        self.assertEqual(set(args), {
            "project_id", "iid", "sha", "ref", "source", "pipeline_id", "target_branch",
        })
        with self.assertRaises(ValidationError):
            Merge.model_validate({**args, "advisory_ci": {"kind": "all_advisory"}})

    def test_strict_delivery_keeps_canceled_optional_downstream_advisory(self):
        value, _, subject = self.delivery_submission(advisory_ci=False)
        observed = self.delivery_observation(
            jobs=[job(1, "build", "success")],
            bridges=[{**job(2, "optional", "success", allow_failure=True),
                      "downstream_pipeline": {"id": 9, "status": "canceled"}}],
        )
        checks = provider_checks(value, observed, "p")
        self.assertTrue(checks.ready(subject))
        self.assertEqual(checks.advisory, ("optional",))
        self.assertEqual({row.check: row.state for row in checks.receipts},
                         {"build": "success", "optional": "cancelled"})

    def test_delivery_rejects_canceled_missing_and_pending_fresh_checks(self):
        value, _, _ = self.delivery_submission(extra_required_checks=("extra",))
        with self.assertRaisesRegex(ValueError, "absent"):
            provider_checks(value, self.delivery_observation(jobs=[
                job(1, "lint", "success", allow_failure=True),
            ]), "p")
        with self.assertRaisesRegex(PermissionError, "canceled delivery check"):
            provider_checks(value, self.delivery_observation(jobs=[
                job(1, "lint", "success", allow_failure=True),
                job(2, "extra", "canceled", allow_failure=True),
            ]), "p")
        value, _, subject = self.delivery_submission(base_sha="b" * 40)
        observed = self.delivery_observation(jobs=[
            job(1, "scan", "failed", allow_failure=True),
        ])
        observed["comparison"] = {
            "base_sha": subject.base_sha, "base_pipeline_id": None,
            "state": "pending", "checks": [], "degraded": [],
        }
        checks = provider_checks(value, observed, "p")
        self.assertTrue(checks.pending)
        self.assertFalse(checks.ready(subject))

    def test_advisory_ci_is_only_for_host_merge_policy(self):
        with self.assertRaises(ValueError):
            self.delivery_submission(
                external={"approvers": [{"user_id": 1, "username": "maintainer"}]},
            )
        with self.assertRaises(ValueError):
            DeliveryAcceptancePolicy.model_validate({
                "grant_id": "grant", "project_id": "1", "target_branch": "main",
                "pipeline_source": "push", "advisory_ci": {"kind": "all_advisory"},
            })
