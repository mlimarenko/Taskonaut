"""Delivery CI comparison against the exact base branch push, fail closed."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from app.connector_errors import ConnectorError
from app.gitlab import GitLab

PROJECT = "7"
SHA = "a" * 40
BASE = "b" * 40
SOURCE = "feat/ci"
TARGET = "main"
MR_IID = 33
PIPELINE = 100
BASE_PIPELINE = 90
MERGE_REQUEST_REF = f"refs/merge-requests/{MR_IID}/head"
CREDENTIALS = {"base_url": "https://git.example", "token": "fixture", "account_scope": "full"}


def pipeline(identifier, sha, ref, source, status, updated_at):
    return {"id": identifier, "project_id": int(PROJECT), "sha": sha, "ref": ref, "source": source,
            "status": status, "web_url": f"https://git.example/pipelines/{identifier}",
            "updated_at": updated_at}


def check(identifier, name, status, *, pipeline_value, stage="test", allow_failure=False,
          started="2026-01-02T00:00:00+00:00", finished="2026-01-02T00:01:00+00:00"):
    return {"id": identifier, "name": name, "stage": stage, "status": status,
            "allow_failure": allow_failure, "started_at": started, "finished_at": finished,
            "pipeline": {"id": pipeline_value["id"], "project_id": pipeline_value["project_id"],
                         "sha": pipeline_value["sha"], "ref": pipeline_value["ref"]}}


class DeliveryFixture:
    def __init__(self):
        self.current_pipeline = pipeline(PIPELINE, SHA, MERGE_REQUEST_REF, "merge_request_event",
                                         "success", "2026-01-02T01:00:00+00:00")
        self.base_pipeline = pipeline(BASE_PIPELINE, BASE, TARGET, "push", "success",
                                      "2026-01-01T01:00:00+00:00")
        self.current_jobs = []
        self.base_jobs = []
        self.current_triggers = []
        self.base_triggers = []
        self.mr_sha = SHA
        self.pipeline_head_sha = SHA
        self.mr_id = 71
        self.mr_reads = 0
        self.later_head_pipeline = {}
        self.target_head = BASE
        self.base_pipeline_available = True
        self.artifacts = {}
        self.jobs = {}
        self.calls = []

    def respond(self, request):
        self.calls.append((request.method, request.url.path, dict(request.url.params)))
        path = request.url.path.removeprefix("/api/v4")
        if path == f"/projects/{PROJECT}/merge_requests/{MR_IID}":
            self.mr_reads += 1
            head = {**self.current_pipeline, "sha": self.pipeline_head_sha}
            if self.mr_reads > 1:
                head.update(self.later_head_pipeline)
            return httpx.Response(200, json={
                "id": self.mr_id, "iid": MR_IID, "project_id": int(PROJECT),
                "source_project_id": int(PROJECT), "target_project_id": int(PROJECT),
                "state": "opened", "sha": self.mr_sha, "source_branch": SOURCE,
                "target_branch": TARGET,
                "head_pipeline": head,
            })
        if path == f"/projects/{PROJECT}/repository/commits/{SOURCE}":
            return httpx.Response(200, json={"id": self.mr_sha})
        if path == f"/projects/{PROJECT}/repository/commits/{TARGET}":
            return httpx.Response(200, json={"id": self.target_head})
        if path == f"/projects/{PROJECT}/pipelines":
            sha = request.url.params.get("sha")
            rows = ([self.current_pipeline] if sha == SHA else
                    [self.base_pipeline] if sha == BASE and self.base_pipeline_available else [])
            return httpx.Response(200, json=rows, headers={"x-next-page": ""})
        if path == f"/projects/{PROJECT}/pipelines/{PIPELINE}":
            return httpx.Response(200, json=self.current_pipeline)
        if path == f"/projects/{PROJECT}/pipelines/{BASE_PIPELINE}":
            return httpx.Response(200, json=self.base_pipeline)
        if path == f"/projects/{PROJECT}/pipelines/{PIPELINE}/jobs":
            return httpx.Response(200, json=self.current_jobs, headers={"x-next-page": ""})
        if path == f"/projects/{PROJECT}/pipelines/{BASE_PIPELINE}/jobs":
            return httpx.Response(200, json=self.base_jobs, headers={"x-next-page": ""})
        if path == f"/projects/{PROJECT}/pipelines/{PIPELINE}/trigger_jobs":
            return httpx.Response(200, json=self.current_triggers, headers={"x-next-page": ""})
        if path == f"/projects/{PROJECT}/pipelines/{BASE_PIPELINE}/trigger_jobs":
            return httpx.Response(200, json=self.base_triggers, headers={"x-next-page": ""})
        if path.endswith("/trigger_jobs"):
            return httpx.Response(200, json=[], headers={"x-next-page": ""})
        if path.endswith("/artifacts"):
            identifier = int(path.split("/jobs/", 1)[1].split("/", 1)[0])
            if request.url.params != httpx.QueryParams({"file_type": "codequality"}):
                raise AssertionError("Expected the standalone Code Quality report, not the job archive")
            if identifier not in self.artifacts:
                return httpx.Response(404, json={"message": "404 Not found"})
            return httpx.Response(200, content=self.artifacts[identifier])
        if path.startswith(f"/projects/{PROJECT}/jobs/"):
            identifier = int(path.rsplit("/", 1)[1])
            job = self.jobs.get(identifier)
            if job is None:
                return httpx.Response(404, json={"message": "404 Not found"})
            return httpx.Response(200, json=job)
        raise AssertionError(f"Unexpected synthetic GitLab request: {request.method} {path}")


class DeliveryCiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fixture = DeliveryFixture()
        original = httpx.AsyncClient
        transport = httpx.MockTransport(self.fixture.respond)
        patcher = patch("app.gitlab.httpx.AsyncClient",
                        side_effect=lambda **kw: original(transport=transport, **kw))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def observe(self):
        return await GitLab(SimpleNamespace()).observe_delivery_ci(
            PROJECT, SHA, SOURCE, TARGET, BASE, "merge_request_event",
            credentials=CREDENTIALS, merge_request_iid=MR_IID, pipeline_id=PIPELINE,
        )

    async def observe_mr_check(self):
        return await GitLab(SimpleNamespace()).call(
            "gitlab_merge_request_ci", {
                "project_id": PROJECT, "iid": MR_IID, "mr_id": 71, "sha": SHA,
                "source_branch": SOURCE, "target_branch": TARGET,
            }, credentials=CREDENTIALS, instance_id="fixture",
        )

    async def test_exact_mr_check_distinguishes_required_failure_from_advisory_failure(self):
        fixture = self.fixture
        fixture.current_pipeline["status"] = "failed"
        fixture.current_jobs = [
            {**check(1, "unit-tests", "failed", pipeline_value=fixture.current_pipeline),
             "failure_reason": "script_failure"},
            check(2, "advisory-lint", "failed", pipeline_value=fixture.current_pipeline, allow_failure=True),
        ]
        result = await self.observe_mr_check()
        self.assertEqual((result["state"], result["sha"], result["mr_id"]), ("failed", SHA, 71))
        self.assertEqual([(job["id"], job["allow_failure"], job["failure_reason"]) for job in result["required"]],
                         [(1, False, "script_failure")])
        self.assertEqual([(job["id"], job["allow_failure"]) for job in result["advisory"]], [(2, True)])
        self.assertTrue(result["complete"])
        self.assertFalse(self.base_requests())
        fixture.current_jobs[0]["status"] = "success"
        self.assertEqual((await self.observe_mr_check())["state"], "ready")
        fixture.current_jobs.pop(0)
        self.assertEqual((await self.observe_mr_check())["state"], "advisory_only")

    async def test_named_job_evidence_is_separate_from_ci_policy(self):
        fixture = self.fixture
        pipeline_value = fixture.current_pipeline
        fixture.current_jobs = [
            check(1, "api-tests", "failed", pipeline_value=pipeline_value, allow_failure=True),
            check(2, "frontend-tests", "success", pipeline_value=pipeline_value, allow_failure=True),
        ]
        fixture.current_triggers = [{
            **check(3, "bridge", "success", pipeline_value=pipeline_value, allow_failure=True),
            "downstream_pipeline": None,
        }]
        result = await self.observe_mr_check()
        self.assertEqual((result["state"], result["sha"], result["pipeline"]["id"], result["complete"]),
                         ("advisory_only", SHA, PIPELINE, True))
        self.assertEqual(result["job_states"], {
            "api-tests": {"id": 1, "status": "failed"},
            "frontend-tests": {"id": 2, "status": "success"},
        })
        self.assertEqual(result["required"], [])
        self.assertEqual(len(result["advisory"]), 3)
        job_paths = [path for _method, path, _args in fixture.calls if path.endswith("/jobs") or "/jobs/" in path]
        self.assertEqual(job_paths, [f"/api/v4/projects/{PROJECT}/pipelines/{PIPELINE}/jobs"])

    async def test_duplicate_job_names_cannot_produce_a_named_receipt(self):
        fixture = self.fixture
        fixture.current_jobs = [
            check(1, "api-tests", "success", pipeline_value=fixture.current_pipeline, allow_failure=True),
            check(2, "api-tests", "failed", pipeline_value=fixture.current_pipeline, allow_failure=True, stage="verify"),
        ]
        with self.assertRaisesRegex(ConnectorError, "duplicate current acceptance checks"):
            await self.observe_mr_check()

    async def test_exact_mr_check_waits_for_current_pipeline_and_refuses_another_mr(self):
        fixture = self.fixture
        fixture.pipeline_head_sha = BASE
        pending = await self.observe_mr_check()
        self.assertEqual((pending["state"], pending["complete"], pending["pipeline"]), ("pending", False, None))
        self.assertEqual(len(fixture.calls), 1)
        fixture.pipeline_head_sha = SHA
        fixture.mr_id += 1
        with self.assertRaisesRegex(ConnectorError, "exact delivery merge request"):
            await self.observe_mr_check()
        fixture.mr_id -= 1
        fixture.mr_sha = BASE
        with self.assertRaisesRegex(ConnectorError, "exact delivery merge request"):
            await self.observe_mr_check()

    async def test_exact_mr_check_accounts_for_required_trigger_jobs(self):
        fixture = self.fixture
        fixture.current_jobs = [check(1, "build", "success", pipeline_value=fixture.current_pipeline)]
        fixture.current_triggers = [{**check(2, "trigger-ci", "running", pipeline_value=fixture.current_pipeline),
                                    "downstream_pipeline": None}]
        self.assertEqual((await self.observe_mr_check())["state"], "pending")
        fixture.current_triggers[0]["status"] = "manual"
        self.assertEqual((await self.observe_mr_check())["state"], "manual")
        fixture.current_triggers[0]["status"] = "canceled"
        self.assertEqual((await self.observe_mr_check())["state"], "blocked")

    async def test_same_pipeline_retry_invalidates_its_earlier_failed_inventory(self):
        fixture = self.fixture
        fixture.current_pipeline["status"] = "failed"
        fixture.current_jobs = [check(1, "unit-tests", "failed", pipeline_value=fixture.current_pipeline)]
        for update in ({"status": "running"}, {"updated_at": "2026-01-02T01:02:00+00:00"}):
            with self.subTest(update=update):
                fixture.mr_reads = 0
                fixture.later_head_pipeline = update
                pending = await self.observe_mr_check()
                self.assertEqual((pending["state"], pending["complete"], pending["required"]),
                                 ("pending", False, []))
                self.assertEqual(pending["job_states"], {})

    async def test_trigger_status_is_not_replaced_by_its_downstream_status(self):
        fixture = self.fixture
        bridge = check(2, "trigger-ci", "success", pipeline_value=fixture.current_pipeline)
        bridge["downstream_pipeline"] = {"id": 101, "status": "failed", "sha": SHA, "ref": SOURCE}
        fixture.current_triggers = [bridge]
        result = await self.observe_mr_check()
        observed, = result["required"]
        self.assertEqual((result["state"], observed["status"], observed["downstream_pipeline"]["status"]),
                         ("ready", "success", "failed"))
        bridge["status"] = "failed"
        self.assertEqual((await self.observe_mr_check())["state"], "failed")

    async def test_absent_trigger_evidence_cannot_authorize_success_or_repair(self):
        fixture = self.fixture
        fixture.current_triggers = [check(2, "trigger-ci", "success", pipeline_value=fixture.current_pipeline)]
        for job_status in ("success", "failed"):
            with self.subTest(job_status=job_status):
                fixture.current_jobs = [check(1, "unit-tests", job_status, pipeline_value=fixture.current_pipeline)]
                with self.assertRaisesRegex(ConnectorError, "complete trigger job evidence"):
                    await self.observe_mr_check()
        fixture.current_triggers[0]["downstream_pipeline"] = None
        result = await self.observe_mr_check()
        self.assertEqual((result["state"], result["complete"]), ("failed", True))

    def add_job(self, job, *, base=False, artifact=None):
        (self.fixture.base_jobs if base else self.fixture.current_jobs).append(job)
        self.fixture.jobs[job["id"]] = {**job, "artifacts": []}
        if artifact is not None:
            self.fixture.jobs[job["id"]]["artifacts"] = [
                {"file_type": "codequality", "filename": "gl-code-quality-report.json", "size": len(artifact)},
            ]
            self.fixture.artifacts[job["id"]] = artifact

    def add_trigger(self, job, *, base=False):
        (self.fixture.base_triggers if base else self.fixture.current_triggers).append(job)

    def code_quality(self, *findings):
        rows = []
        for finding in findings:
            if isinstance(finding, str):
                fingerprint, check_name, description, severity = finding, "quality", "finding", "major"
            elif len(finding) == 1:
                fingerprint, check_name, description, severity = (
                    finding[0], "quality", "finding", "major")
            else:
                fingerprint, check_name, description, severity = finding
            rows.append({"fingerprint": fingerprint, "check_name": check_name,
                         "description": description, "severity": severity})
        return json.dumps(rows).encode()

    def base_requests(self):
        return [call for call in self.fixture.calls
                if call[1].endswith("/repository/commits/" + TARGET) or call[2].get("sha") == BASE]

    def failed_trivy(self, identifier, *, base, diagnostics):
        value = check(identifier, "trivy:source", "failed", pipeline_value=(
            self.fixture.base_pipeline if base else self.fixture.current_pipeline),
            stage="security", allow_failure=True,
            started="2026-01-01T00:00:00+00:00" if base else "2026-01-02T00:00:00+00:00",
            finished="2026-01-01T00:00:30+00:00" if base else "2026-01-02T00:00:30+00:00")
        self.add_job(value, base=base, artifact=self.code_quality(*diagnostics))
        return value

    async def test_green_pipeline_needs_no_baseline_read(self):
        self.add_job(check(1, "server:test", "success", pipeline_value=self.fixture.current_pipeline))
        observation = await self.observe()
        self.assertEqual(observation["comparison"], {
            "base_sha": BASE, "base_pipeline_id": None, "state": "green",
            "checks": [], "degraded": [],
        })
        self.assertEqual(self.base_requests(), [])

    async def test_previously_failed_check_with_matching_diagnostics_is_degraded(self):
        self.add_job(check(1, "server:test", "success", pipeline_value=self.fixture.current_pipeline))
        self.failed_trivy(2, base=False, diagnostics=("fp-1",))
        self.failed_trivy(12, base=True, diagnostics=("fp-1",))
        observation = await self.observe()
        self.assertEqual(observation["comparison"], {
            "base_sha": BASE, "base_pipeline_id": BASE_PIPELINE, "state": "unchanged_failures",
            "checks": [], "degraded": ["trivy:source"],
        })
        self.assertEqual(
            [call for call in self.fixture.calls if call[1].endswith("/artifacts")],
            [("GET", f"/api/v4/projects/{PROJECT}/jobs/{job}/artifacts", {"file_type": "codequality"})
             for job in (2, 12)],
        )

    async def test_improved_diagnostics_remain_degraded(self):
        self.failed_trivy(2, base=False, diagnostics=("fp-1",))
        self.failed_trivy(12, base=True, diagnostics=("fp-1", "fp-2"))
        comparison = (await self.observe())["comparison"]
        self.assertEqual(comparison["state"], "unchanged_failures")
        self.assertEqual(comparison["degraded"], ["trivy:source"])

    async def test_changed_diagnostic_is_a_regression(self):
        self.failed_trivy(2, base=False, diagnostics=("fp-new",))
        self.failed_trivy(12, base=True, diagnostics=("fp-old",))
        comparison = (await self.observe())["comparison"]
        self.assertEqual(comparison["state"], "regression")
        self.assertEqual(comparison["checks"], ["trivy:source"])
        self.assertEqual(comparison["degraded"], [])

    async def test_same_fingerprint_with_another_check_name_is_a_regression(self):
        self.failed_trivy(2, base=False,
                          diagnostics=(("fp-1", "check-a", "same finding", "major"),))
        self.failed_trivy(12, base=True,
                          diagnostics=(("fp-1", "check-b", "same finding", "major"),))
        comparison = (await self.observe())["comparison"]
        self.assertEqual(comparison["state"], "regression")
        self.assertEqual(comparison["checks"], ["trivy:source"])

    async def test_same_fingerprint_with_worse_severity_is_a_regression(self):
        self.failed_trivy(2, base=False,
                          diagnostics=(("fp-1", "check-a", "same finding", "critical"),))
        self.failed_trivy(12, base=True,
                          diagnostics=(("fp-1", "check-a", "same finding", "major"),))
        comparison = (await self.observe())["comparison"]
        self.assertEqual(comparison["state"], "regression")
        self.assertEqual(comparison["checks"], ["trivy:source"])

    async def test_incomplete_code_quality_shape_is_unverifiable(self):
        self.failed_trivy(2, base=False, diagnostics=(("fp-1",),))
        base = check(12, "trivy:source", "failed", pipeline_value=self.fixture.base_pipeline,
                     stage="security", allow_failure=True,
                     started="2026-01-01T00:00:00+00:00",
                     finished="2026-01-01T00:00:30+00:00")
        self.add_job(base, base=True, artifact=self.code_quality("fp-1"))
        finding = {"fingerprint": "fp-1", "check_name": "check-a", "description": "finding"}
        for document in ({**finding}, {**finding, "severity": []}):
            with self.subTest(document=document):
                self.fixture.artifacts[2] = json.dumps([document]).encode()
                comparison = (await self.observe())["comparison"]
                self.assertEqual(comparison["state"], "unverifiable")
                self.assertEqual(comparison["checks"], ["trivy:source"])

    async def test_failed_bridge_downstream_is_not_green(self):
        bridge = check(3, "deploy:candidate", "success", pipeline_value=self.fixture.current_pipeline,
                       stage="deploy", allow_failure=False)
        bridge["downstream_pipeline"] = {"id": 101, "status": "failed", "sha": SHA,
                                         "ref": MERGE_REQUEST_REF}
        self.add_trigger(bridge)
        comparison = (await self.observe())["comparison"]
        self.assertEqual(comparison["state"], "regression")
        self.assertEqual(comparison["checks"], ["deploy:candidate"])

    async def test_new_advisory_failure_is_caught(self):
        self.add_job(check(12, "trivy:source", "success", pipeline_value=self.fixture.base_pipeline,
                           stage="security", allow_failure=True,
                           started="2026-01-01T00:00:00+00:00",
                           finished="2026-01-01T00:01:00+00:00"), base=True)
        self.failed_trivy(2, base=False, diagnostics=("fp-1",))
        comparison = (await self.observe())["comparison"]
        self.assertEqual(comparison["state"], "regression")
        self.assertEqual(comparison["checks"], ["trivy:source"])

    async def test_failure_without_diagnostic_artifact_is_unverifiable(self):
        current = check(2, "sonar:scan", "failed", pipeline_value=self.fixture.current_pipeline,
                        stage="quality", allow_failure=True)
        base = check(12, "sonar:scan", "failed", pipeline_value=self.fixture.base_pipeline,
                     stage="quality", allow_failure=True,
                     started="2026-01-01T00:00:00+00:00",
                     finished="2026-01-01T00:00:30+00:00")
        self.add_job(current)
        self.add_job(base, base=True)
        comparison = (await self.observe())["comparison"]
        self.assertEqual(comparison["state"], "unverifiable")
        self.assertEqual(comparison["checks"], ["sonar:scan"])
        self.assertEqual(comparison["degraded"], [])

    async def test_archive_filename_is_not_a_code_quality_report(self):
        self.failed_trivy(2, base=False, diagnostics=("fp-1",))
        self.failed_trivy(12, base=True, diagnostics=("fp-1",))
        self.fixture.jobs[2]["artifacts"][0]["file_type"] = "archive"
        comparison = (await self.observe())["comparison"]
        self.assertEqual(comparison["state"], "unverifiable")
        self.assertEqual(comparison["checks"], ["trivy:source"])
        self.assertFalse(any(call[1].endswith("/jobs/2/artifacts") for call in self.fixture.calls))

    async def test_report_not_found_is_unverifiable_without_an_archive_read(self):
        self.failed_trivy(2, base=False, diagnostics=("fp-1",))
        self.failed_trivy(12, base=True, diagnostics=("fp-1",))
        del self.fixture.artifacts[2]
        comparison = (await self.observe())["comparison"]
        self.assertEqual(comparison["state"], "unverifiable")
        self.assertEqual(comparison["checks"], ["trivy:source"])

    async def test_missing_base_pipeline_never_becomes_permission(self):
        self.fixture.base_pipeline_available = False
        self.failed_trivy(2, base=False, diagnostics=("fp-1",))
        comparison = (await self.observe())["comparison"]
        self.assertEqual(comparison, {
            "base_sha": BASE, "base_pipeline_id": None, "state": "unverifiable",
            "checks": ["trivy:source"], "degraded": [],
        })

    async def test_running_checks_stay_pending_without_baseline_read(self):
        self.fixture.current_pipeline["status"] = "running"
        self.add_job(check(1, "server:test", "running", pipeline_value=self.fixture.current_pipeline,
                           started="2026-01-02T00:00:00+00:00", finished=None))
        comparison = (await self.observe())["comparison"]
        self.assertEqual(comparison["state"], "pending")
        self.assertEqual(self.base_requests(), [])

    async def test_canceled_advisory_check_is_not_green(self):
        self.add_job(check(1, "ui:preview", "canceled", pipeline_value=self.fixture.current_pipeline,
                           stage="review", allow_failure=True, finished=None))
        comparison = (await self.observe())["comparison"]
        self.assertEqual(comparison["state"], "unverifiable")
        self.assertEqual(comparison["checks"], ["ui:preview"])
        self.assertEqual(self.base_requests(), [])

    async def test_canceling_advisory_check_stays_pending(self):
        self.fixture.current_pipeline["status"] = "running"
        self.add_job(check(1, "ui:preview", "canceling", pipeline_value=self.fixture.current_pipeline,
                           stage="review", allow_failure=True, finished=None))
        comparison = (await self.observe())["comparison"]
        self.assertEqual(comparison["state"], "pending")

    async def test_untouched_manual_release_stays_exempt(self):
        self.add_job(check(1, "deploy:prod", "manual", pipeline_value=self.fixture.current_pipeline,
                           stage="release", allow_failure=True, started=None, finished=None))
        comparison = (await self.observe())["comparison"]
        self.assertEqual(comparison["state"], "green")
        self.assertEqual(comparison["checks"], [])

    async def test_non_numeric_project_id_is_refused_before_any_request(self):
        with self.assertRaisesRegex(ConnectorError, "numeric project id"):
            await GitLab(SimpleNamespace()).observe_delivery_ci(
                "group/project", SHA, SOURCE, TARGET, BASE, "merge_request_event",
                credentials=CREDENTIALS, merge_request_iid=MR_IID, pipeline_id=PIPELINE)
        self.assertEqual(self.fixture.calls, [])

    async def test_stale_merge_request_head_is_refused(self):
        self.fixture.mr_sha = "c" * 40
        with self.assertRaisesRegex(ConnectorError, "exact delivery merge request"):
            await self.observe()

    async def test_stale_base_branch_head_is_refused(self):
        self.fixture.target_head = "c" * 40
        self.failed_trivy(2, base=False, diagnostics=("fp-1",))
        with self.assertRaisesRegex(ConnectorError, "no longer names the submitted candidate"):
            await self.observe()

    async def test_baseline_failure_after_the_candidate_started_is_unverifiable(self):
        self.failed_trivy(2, base=False, diagnostics=("fp-1",))
        base = check(12, "trivy:source", "failed", pipeline_value=self.fixture.base_pipeline,
                     stage="security", allow_failure=True,
                     started="2026-01-03T00:00:00+00:00",
                     finished="2026-01-03T00:00:30+00:00")
        self.add_job(base, base=True, artifact=self.code_quality("fp-1"))
        comparison = (await self.observe())["comparison"]
        self.assertEqual(comparison["state"], "unverifiable")
        self.assertEqual(comparison["checks"], ["trivy:source"])
        self.assertEqual(comparison["degraded"], [])


if __name__ == "__main__":
    unittest.main()
