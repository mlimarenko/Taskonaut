"""Only required provider checks can hold or reject a Git candidate."""

import unittest
from types import SimpleNamespace

from taskonaut.acceptance import Candidate
from taskonaut.acceptance_contracts import GitAcceptancePolicy, GitSubject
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
