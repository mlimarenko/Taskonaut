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
from taskonaut.acceptance_service import provider_checks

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
