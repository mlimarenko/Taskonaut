"""Delivery CI comparison against the exact base branch push, fail closed."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from app.connector_errors import ConnectorError
from app.integrations.gitlab import (
    PIPELINE_CI_COMPARISON_OPERATION,
    PREPARE_CI_REPAIR_OPERATION,
    GitLab,
    delivery_ci_owner_checks_ready,
    prepare_commit,
)

from taskonaut.agent_graph_contracts import DeterministicNode
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.integrations.remediation_admission import requires_host_only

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
        self.pipeline_reads = 0
        self.later_pipeline = {}
        self.later_base_pipeline = {}
        self.trigger_pagination_headers = {"x-next-page": ""}
        self.mr_sha = SHA
        self.pipeline_head_sha = SHA
        self.mr_id = 71
        self.draft = False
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
                "target_branch": TARGET, "draft": self.draft,
                "diff_refs": {"base_sha": BASE, "head_sha": self.mr_sha},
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
            self.pipeline_reads += 1
            value = self.current_pipeline | (self.later_pipeline if self.pipeline_reads > 1 else {})
            return httpx.Response(200, json=value)
        if path == f"/projects/{PROJECT}/pipelines/{BASE_PIPELINE}":
            value = self.base_pipeline | (self.later_base_pipeline if self.pipeline_reads else {})
            return httpx.Response(200, json=value)
        if path == f"/projects/{PROJECT}/pipelines/{PIPELINE}/jobs":
            return httpx.Response(200, json=self.current_jobs, headers={"x-next-page": ""})
        if path == f"/projects/{PROJECT}/pipelines/{BASE_PIPELINE}/jobs":
            return httpx.Response(200, json=self.base_jobs, headers={"x-next-page": ""})
        if path == f"/projects/{PROJECT}/pipelines/{PIPELINE}/trigger_jobs":
            return httpx.Response(200, json=self.current_triggers, headers=self.trigger_pagination_headers)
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
        patcher = patch("app.integrations.gitlab.httpx.AsyncClient",
                        side_effect=lambda **kw: original(transport=transport, **kw))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def observe(self):
        return await GitLab(SimpleNamespace()).observe_delivery_ci(
            PROJECT, SHA, SOURCE, TARGET, BASE, "merge_request_event",
            credentials=CREDENTIALS, merge_request_iid=MR_IID, pipeline_id=PIPELINE,
        )

    async def observe_mr_check(self, **overrides):
        return await GitLab(SimpleNamespace()).call(
            "gitlab_merge_request_ci", {
                "project_id": PROJECT, "iid": MR_IID, "mr_id": 71, "sha": SHA,
                "source_branch": SOURCE, "target_branch": TARGET, **overrides,
            }, credentials=CREDENTIALS, instance_id="fixture",
        )

    async def observe_exact_pipeline(self, **overrides):
        return await GitLab(SimpleNamespace()).call(
            "gitlab_pipeline_ci", {
                "project_id": PROJECT, "pipeline_id": PIPELINE, "sha": SHA,
                "ref": SOURCE, "source": "schedule", **overrides,
            }, credentials=CREDENTIALS, instance_id="fixture",
        )

    async def compare_pipelines(self):
        return await GitLab(SimpleNamespace()).call(
            PIPELINE_CI_COMPARISON_OPERATION, {
                "project_id": PROJECT, "pipeline_a": BASE_PIPELINE, "pipeline_b": PIPELINE,
            }, credentials=CREDENTIALS, instance_id="fixture",
        )

    def comparison_pair(self):
        fixture = self.fixture
        for attr, created, finished, job_finished, identifier in (
            ("base", "00:00:00", "00:01:01.9", "00:01:00", 1),
            ("current", "00:00:00", "00:09:00", "00:07:51.636", 2),
        ):
            parent = getattr(fixture, f"{attr}_pipeline") | {
                "ref": TARGET, "source": "push",
                "created_at": f"2026-01-02T{created}Z", "finished_at": f"2026-01-02T{finished}Z",
            }
            setattr(fixture, f"{attr}_pipeline", parent)
            job = check(identifier, "build", "success", pipeline_value=parent, finished=f"2026-01-02T{job_finished}Z")
            setattr(fixture, f"{attr}_jobs", [job])

    async def test_native_comparison_reports_exact_times_and_one_measurement_without_model(self):
        self.comparison_pair()
        self.fixture.base_jobs[0]["queued_duration"] = 12.5
        self.fixture.base_jobs.append(
            check(3, "lint", "success", pipeline_value=self.fixture.base_pipeline, allow_failure=True)
            | {"queued_duration": 190},
        )
        self.fixture.current_jobs.append(
            check(4, "lint", "success", pipeline_value=self.fixture.current_pipeline, allow_failure=True)
            | {"queued_duration": 100},
        )
        result = await self.compare_pipelines()
        self.assertTrue(requires_host_only(PIPELINE_CI_COMPARISON_OPERATION))
        node = DeterministicNode(
            id="compare", label="Compare CI", operation=PIPELINE_CI_COMPARISON_OPERATION,
            grant_id="gitlab-test", outcomes=("success",),
            outputs=("a", "b", "measurement_state", "next_measurement", "limitation"),
        )
        output = AgentGraphs.deterministic_result(node, result)
        self.assertEqual(output.data, result)
        self.assertEqual(result["a"]["coverage"], {"complete": True, "include_retried": False})
        self.assertEqual(result["a"]["pipeline"]["sha"], BASE)
        self.assertEqual(result["b"]["pipeline"]["sha"], SHA)
        self.assertEqual(result["b"]["timing"]["last_required_result"]["seconds_from_created"], 471.636)
        self.assertEqual(result["b"]["timing"]["pipeline"]["reported_queue_seconds"], None)
        self.assertEqual(result["a"]["timing"]["job_queue"]["observed_max"]["id"], 3)
        self.assertEqual(result["b"]["timing"]["job_queue"]["observed_max"]["id"], 4)
        self.assertEqual(result["a"]["timing"]["matched_required_attempt"], {
            "id": 1, "name": "build", "queued_seconds": 12.5, "execution_seconds": 60.0,
        })
        self.assertEqual(result["b"]["timing"]["matched_required_attempt"], {
            "id": 2, "name": "build", "queued_seconds": None, "execution_seconds": 471.636,
        })
        self.assertNotIn("required_jobs", result["b"])
        self.assertIn("Last required job #1 (success) at 60.0 s from creation", output.summary)
        self.assertIn("Last required job #2 (success) at 471.636 s from creation", output.summary)
        self.assertIn("reported pipeline queue: unknown", output.summary)
        self.assertIn("Matched required job #1: queue: 12.5 s; execution: 60.0 s.", output.summary)
        self.assertIn("Matched required job #2: queue: unknown; execution: 471.636 s.", output.summary)
        self.assertEqual(result["measurement_state"], "same_name_candidate")
        self.assertIn("attempts #1 and #2 share a job name", result["next_measurement"])
        base = f"/api/v4/projects/{PROJECT}/pipelines/{BASE_PIPELINE}"
        current = f"/api/v4/projects/{PROJECT}/pipelines/{PIPELINE}"
        expected = [base, base + "/jobs", base + "/trigger_jobs", current, current + "/jobs",
                    current + "/trigger_jobs", current, base]
        self.assertEqual([(method, path) for method, path, _ in self.fixture.calls],
                         [("GET", path) for path in expected])

    async def test_native_comparison_refuses_a_pair_if_the_second_identity_moves(self):
        self.comparison_pair()
        self.fixture.later_pipeline = {"sha": "c" * 40}
        with self.assertRaisesRegex(ConnectorError, "another acceptance pipeline identity"):
            await self.compare_pipelines()

    async def test_native_comparison_rechecks_first_pipeline_after_the_second_inventory(self):
        self.comparison_pair()
        self.fixture.later_base_pipeline = {"updated_at": "2026-01-02T01:01:00Z"}
        with self.assertRaisesRegex(ConnectorError, "pipeline changed during observation"):
            await self.compare_pipelines()

    async def test_native_comparison_requires_evidence_when_no_required_job_matches(self):
        self.comparison_pair()
        self.fixture.base_jobs[0]["allow_failure"] = True
        self.fixture.current_jobs[0]["allow_failure"] = True
        result = await self.compare_pipelines()
        self.assertEqual(result["a"]["timing"]["jobs"]["required"]["count"], 0)
        self.assertEqual(result["b"]["timing"]["jobs"]["required"]["count"], 0)
        self.assertEqual(result["measurement_state"], "needs_job_evidence")
        self.assertIsNone(result["a"]["timing"]["last_required_result"])
        self.assertIsNone(result["a"]["timing"]["matched_required_attempt"])
        self.assertIsNone(result["b"]["timing"]["matched_required_attempt"])
        self.assertIn("Identify the latest required attempts", result["next_measurement"])

    async def test_native_comparison_does_not_match_names_across_refs(self):
        self.comparison_pair()
        self.fixture.current_pipeline["ref"] = "another-ref"
        self.fixture.current_jobs[0]["pipeline"]["ref"] = "another-ref"
        result = await self.compare_pipelines()
        self.assertEqual(result["measurement_state"], "needs_job_evidence")

    async def test_native_comparison_finds_required_matches_with_different_longest_jobs(self):
        self.comparison_pair()
        self.fixture.base_jobs.append(
            check(3, "test", "success", pipeline_value=self.fixture.base_pipeline,
                  finished="2026-01-02T00:00:40Z") | {"queued_duration": 0},
        )
        self.fixture.current_jobs.append(
            check(4, "test", "success", pipeline_value=self.fixture.current_pipeline,
                  finished="2026-01-02T00:08:10Z") | {"queued_duration": 29.5},
        )
        result = await self.compare_pipelines()
        self.assertEqual(result["a"]["timing"]["observed_max_required_job_elapsed"]["name"], "build")
        self.assertEqual(result["b"]["timing"]["observed_max_required_job_elapsed"]["name"], "test")
        self.assertEqual(result["measurement_state"], "same_name_candidate")
        self.assertIn("attempts #3 and #4 share a job name", result["next_measurement"])
        self.assertEqual(result["a"]["timing"]["matched_required_attempt"], {
            "id": 3, "name": "test", "queued_seconds": 0, "execution_seconds": 40.0,
        })
        self.assertEqual(result["b"]["timing"]["matched_required_attempt"], {
            "id": 4, "name": "test", "queued_seconds": 29.5, "execution_seconds": 490.0,
        })

    async def test_exact_pipeline_keeps_jobs_and_bridge_evidence_separate(self):
        fixture = self.fixture
        parent = pipeline(
            PIPELINE, SHA, SOURCE, "schedule", "failed", "2026-01-02T01:00:00+00:00",
        )
        fixture.current_pipeline = parent | {
            "created_at": "2026-01-02T00:00:00+00:00", "finished_at": "2026-01-02T00:04:10+00:00",
            "duration": 240, "queued_duration": 5,
        }
        child = {"id": 101, "status": "failed", "sha": SHA, "ref": SOURCE}
        fixture.current_jobs = [
            check(1, "build", "success", pipeline_value=parent, started="2026-01-02T00:00:10+00:00")
            | {"unrelated": "not part of the receipt", "queued_duration": 12.5},
            check(2, "lint", "failed", pipeline_value=parent, allow_failure=True,
                  finished="2026-01-02T00:04:00+00:00"),
        ]
        fixture.current_triggers = [
            check(3, "launch-child", "failed", pipeline_value=parent, finished="2026-01-02T00:02:00+00:00")
            | {"downstream_pipeline": child, "queued_duration": 9000},
        ]
        result = await self.observe_exact_pipeline()
        self.assertEqual(result["pipeline"], parent)
        self.assertEqual((result["jobs_state"], result["required_state"]), ("ready", "failed"))
        self.assertEqual(result["required_jobs"], [{"id": 1, "name": "build", "status": "success"}])
        self.assertEqual(result["advisory_jobs"], [{"id": 2, "name": "lint", "status": "failed"}])
        self.assertEqual(result["bridges"], [{
            "id": 3, "name": "launch-child", "status": "failed", "allow_failure": False,
            "downstream_pipeline": child,
        }])
        self.assertEqual(result["coverage"], {"complete": True, "include_retried": False})
        timing = result["timing"]
        self.assertEqual(timing["pipeline"], {
            "created_at": "2026-01-02T00:00:00+00:00", "finished_at": "2026-01-02T00:04:10+00:00",
            "reported_duration_seconds": 240, "reported_queue_seconds": 5, "wall_seconds": 250.0,
        })
        self.assertEqual(timing["jobs"], {
            "required": {"count": 1, "statuses": {"success": 1}},
            "advisory": {"count": 1, "statuses": {"failed": 1}},
        })
        self.assertEqual(timing["bridges"]["required"], {"count": 1, "statuses": {"failed": 1}})
        self.assertEqual(timing["last_required_result"], {
            "kind": "bridge", "id": 3, "name": "launch-child", "status": "failed",
            "finished_at": "2026-01-02T00:02:00+00:00", "seconds_from_created": 120.0,
        })
        self.assertEqual(timing["job_queue"], {
            "observed": 1, "total": 2, "observed_max": {"id": 1, "name": "build", "seconds": 12.5},
        })
        self.assertEqual(timing["observed_max_required_job_elapsed"], {"id": 1, "name": "build", "seconds": 50.0})
        self.assertEqual(timing["observed_max_advisory_job_elapsed"], {"id": 2, "name": "lint", "seconds": 240.0})
        path = f"/api/v4/projects/{PROJECT}/pipelines/{PIPELINE}"
        self.assertEqual(fixture.calls, [
            ("GET", path, {}),
            ("GET", path + "/jobs", {"include_retried": "false", "page": "1", "per_page": "100"}),
            ("GET", path + "/trigger_jobs", {"page": "1", "per_page": "100"}),
            ("GET", path, {}),
        ])

    async def test_exact_pipeline_does_not_invent_missing_times_or_a_pending_required_result(self):
        fixture = self.fixture
        parent = fixture.current_pipeline = pipeline(
            PIPELINE, SHA, SOURCE, "schedule", "running", "2026-01-02T01:00:00+00:00",
        )
        fixture.current_jobs = [
            check(1, "build", "success", pipeline_value=parent) | {"queued_duration": True},
            check(2, "test", "pending", pipeline_value=parent, started=None, finished=None)
            | {"queued_duration": -1},
        ]
        result = await self.observe_exact_pipeline()
        timing = result["timing"]
        self.assertEqual(result["required_state"], "pending")
        self.assertTrue(all(value is None for value in timing["pipeline"].values()))
        self.assertIsNone(timing["last_required_result"])
        self.assertEqual(timing["job_queue"], {"observed": 0, "total": 2, "observed_max": None})

    async def test_exact_pipeline_refuses_wrong_revision_before_inventory(self):
        fixture = self.fixture
        fixture.current_pipeline["source"] = "schedule"
        fixture.current_pipeline["ref"] = SOURCE
        with self.assertRaisesRegex(ConnectorError, "another acceptance pipeline identity"):
            await self.observe_exact_pipeline(sha=BASE)
        self.assertEqual([(method, path) for method, path, _ in fixture.calls],
                         [("GET", f"/api/v4/projects/{PROJECT}/pipelines/{PIPELINE}")])

    async def test_exact_pipeline_refuses_unknown_bridge_coverage_and_changed_readback(self):
        fixture = self.fixture
        fixture.current_pipeline = pipeline(
            PIPELINE, SHA, SOURCE, "schedule", "success", "2026-01-02T01:00:00+00:00",
        )
        fixture.current_jobs = [check(1, "unit-tests", "success", pipeline_value=fixture.current_pipeline)]
        fixture.trigger_pagination_headers = {}
        with self.assertRaisesRegex(ConnectorError, "pagination coverage is unknown"):
            await self.observe_exact_pipeline()
        fixture.trigger_pagination_headers = {"x-next-page": ""}
        fixture.pipeline_reads = 0
        fixture.later_pipeline = {"updated_at": "2026-01-02T01:01:00+00:00"}
        with self.assertRaisesRegex(ConnectorError, "pipeline changed during observation"):
            await self.observe_exact_pipeline()
        fixture.pipeline_reads = 0
        fixture.later_pipeline = {"queued_duration": 2}
        with self.assertRaisesRegex(ConnectorError, "pipeline changed during observation"):
            await self.observe_exact_pipeline()

    async def test_exact_pipeline_timeout_does_not_confirm_inventory(self):
        with patch.object(GitLab, "exact_pipeline_checks", side_effect=TimeoutError), self.assertRaisesRegex(
                ConnectorError, "exceeded its time budget"):
            await self.observe_exact_pipeline()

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
        self.assertIs(result["advisory_clear"], False)
        actions = [{"action": "update", "file_path": path,
                    "replace_exact": {"anchor": anchor, "replacement": "fixed"}}
                   for path, anchor in (("src/a", "first"), ("src/b", "second"), ("src/a", "third"))]
        message = "fix(TSK-1275): correct CI errors"
        self.assertEqual(prepare_commit(PREPARE_CI_REPAIR_OPERATION, {
            "project_id": PROJECT, "start_sha": SHA, "issue_key": "TSK-1275",
            "ci": result, "bucket": "required", "job_index": 0, "job_id": 1,
            "finding": "Two related failures", "actions": actions, "commit_message": message,
        }), {"actions": actions, "commit_message": message})
        self.assertFalse(self.base_requests())
        fixture.current_jobs[0]["status"] = "success"
        self.assertEqual((await self.observe_mr_check())["state"], "ready")
        fixture.current_jobs.pop(0)
        advisory_only = await self.observe_mr_check()
        self.assertEqual(advisory_only["state"], "advisory_only")
        self.assertIs(advisory_only["advisory_clear"], False)

    async def test_pipeline_wait_reads_only_the_pinned_head_until_it_settles(self):
        fixture = self.fixture
        fixture.current_pipeline["status"] = "running"
        fixture.current_jobs = [check(1, "unit", "running", pipeline_value=fixture.current_pipeline)]
        waiting = await self.observe_mr_check(wait_for_pipeline=True, wait_for_advisory=True)
        self.assertEqual((waiting["state"], waiting["complete"], waiting["pipeline"]), ("pending", False, None))
        self.assertEqual((waiting["required"], waiting["advisory"], waiting["job_states"]), ([], [], {}))
        self.assertIs(waiting["advisory_clear"], False)
        self.assertEqual(len(fixture.calls), 1)
        self.assertEqual(fixture.mr_reads, 1)
        self.assertTrue((await self.observe_mr_check())["complete"])
        fixture.current_pipeline["status"] = "success"
        fixture.current_jobs = [check(1, "unit", "success", pipeline_value=fixture.current_pipeline)]
        finished = await self.observe_mr_check(wait_for_pipeline=True)
        self.assertEqual((finished["state"], finished["complete"], finished["pipeline"]["id"]),
                         ("ready", True, PIPELINE))
        self.assertEqual(finished["job_states"], {"unit": {"id": 1, "status": "success"}})

    async def test_pipeline_wait_still_refuses_a_foreign_running_pipeline(self):
        self.fixture.current_pipeline.update(status="running", project_id=int(PROJECT) + 1)
        with self.assertRaises(ConnectorError):
            await self.observe_mr_check(wait_for_pipeline=True)
        self.assertEqual(len(self.fixture.calls), 1)

    async def test_advisory_wait_is_optional_and_reports_pending_until_failed_advisory(self):
        fixture = self.fixture
        fixture.current_pipeline["status"] = "success"
        active = check(1, "advisory-tests", "running", pipeline_value=fixture.current_pipeline,
                       allow_failure=True, finished=None)
        fixture.current_jobs = [active]
        default = await self.observe_mr_check()
        self.assertEqual((default["state"], default["advisory"][0]["status"], default["complete"]),
                         ("advisory_only", "running", True))
        self.assertIs(default["advisory_clear"], False)

        pending = await self.observe_mr_check(wait_for_advisory=True)
        self.assertEqual(pending["state"], "pending")
        self.assertEqual((pending["project_id"], pending["iid"], pending["mr_id"], pending["sha"]),
                         (PROJECT, MR_IID, 71, SHA))
        self.assertEqual(pending["pipeline"]["id"], PIPELINE)
        self.assertEqual(pending["required"], [])
        self.assertEqual([(row["name"], row["status"], row["allow_failure"]) for row in pending["advisory"]],
                         [("advisory-tests", "running", True)])
        self.assertEqual(pending["job_states"], {"advisory-tests": {"id": 1, "status": "running"}})
        self.assertTrue(pending["complete"])
        self.assertIs(pending["advisory_clear"], False)

        active["status"] = "failed"
        active["finished_at"] = "2026-01-02T00:01:00+00:00"
        finished = await self.observe_mr_check(wait_for_advisory=True)
        self.assertEqual(finished["state"], "advisory_only")
        self.assertEqual(finished["pipeline"]["status"], "success")
        self.assertEqual(finished["required"], [])
        self.assertEqual([(row["name"], row["status"], row["allow_failure"]) for row in finished["advisory"]],
                         [("advisory-tests", "failed", True)])
        self.assertEqual(finished["job_states"], {"advisory-tests": {"id": 1, "status": "failed"}})
        self.assertIs(finished["advisory_clear"], False)

    async def test_advisory_wait_ignores_skipped_and_unstarted_manual_jobs(self):
        fixture = self.fixture
        fixture.current_pipeline["status"] = "success"
        fixture.current_jobs = [
            check(1, "advisory-skipped", "skipped", pipeline_value=fixture.current_pipeline,
                  allow_failure=True, started=None, finished=None),
            check(2, "advisory-manual", "manual", pipeline_value=fixture.current_pipeline,
                  allow_failure=True, started=None, finished=None),
        ]
        result = await self.observe_mr_check(wait_for_advisory=True)
        self.assertEqual(result["state"], "advisory_only")
        self.assertEqual([(row["name"], row["status"]) for row in result["advisory"]],
                         [("advisory-skipped", "skipped"), ("advisory-manual", "manual")])

    async def test_advisory_wait_holds_empty_inventory_pending(self):
        fixture = self.fixture
        fixture.current_pipeline["status"] = "success"
        fixture.current_jobs = []
        fixture.current_triggers = []
        default = await self.observe_mr_check()
        self.assertEqual(default["state"], "blocked")
        self.assertIs(default["advisory_clear"], False)
        waiting = await self.observe_mr_check(wait_for_advisory=True)
        self.assertEqual((waiting["state"], waiting["complete"], waiting["pipeline"]["id"]),
                         ("pending", True, PIPELINE))
        self.assertEqual((waiting["required"], waiting["advisory"]), ([], []))
        self.assertIs(waiting["advisory_clear"], False)

    async def test_advisory_wait_does_not_change_state_when_required_jobs_exist(self):
        fixture = self.fixture
        fixture.current_pipeline["status"] = "success"
        fixture.current_jobs = [
            check(1, "required-tests", "success", pipeline_value=fixture.current_pipeline),
            check(2, "advisory-tests", "running", pipeline_value=fixture.current_pipeline,
                  allow_failure=True, finished=None),
        ]
        result = await self.observe_mr_check(wait_for_advisory=True)
        self.assertEqual(result["state"], "ready")
        self.assertEqual([(row["name"], row["allow_failure"]) for row in result["required"]],
                         [("required-tests", False)])
        self.assertEqual([(row["name"], row["status"], row["allow_failure"]) for row in result["advisory"]],
                         [("advisory-tests", "running", True)])
        self.assertIs(result["advisory_clear"], False)

    async def test_advisory_clear_requires_nonempty_all_advisory_effective_success(self):
        fixture = self.fixture
        fixture.current_pipeline["status"] = "success"
        fixture.current_jobs = [
            check(1, "advisory-tests", "success", pipeline_value=fixture.current_pipeline, allow_failure=True),
        ]
        fixture.current_triggers = [{
            **check(2, "advisory-deploy", "success", pipeline_value=fixture.current_pipeline,
                    stage="deploy", allow_failure=True),
            "downstream_pipeline": {"id": 101, "status": "success", "sha": SHA, "ref": SOURCE},
        }]
        result = await self.observe_mr_check()
        self.assertEqual((result["state"], result["required"], len(result["advisory"])), ("advisory_only", [], 2))
        self.assertIs(result["advisory_clear"], True)

        fixture.current_jobs.append(
            check(3, "required-unit", "success", pipeline_value=fixture.current_pipeline),
        )
        result = await self.observe_mr_check()
        self.assertEqual((result["state"], result["advisory_clear"]), ("ready", False))
        fixture.current_jobs.pop()

        fixture.current_triggers[0]["downstream_pipeline"]["status"] = "failed"
        result = await self.observe_mr_check()
        self.assertEqual((result["state"], result["advisory_clear"]), ("advisory_only", False))

        fixture.current_triggers[0]["downstream_pipeline"]["status"] = "success"
        fixture.current_triggers[0]["status"] = "failed"
        result = await self.observe_mr_check()
        self.assertEqual((result["state"], result["advisory_clear"]), ("advisory_only", False))

        fixture.current_triggers[0]["status"] = "success"
        fixture.current_jobs[0]["status"] = "failed"
        result = await self.observe_mr_check()
        self.assertEqual((result["state"], result["advisory_clear"]), ("advisory_only", False))

        fixture.current_jobs[0]["status"] = "success"
        fixture.current_pipeline["status"] = "failed"
        result = await self.observe_mr_check()
        self.assertIs(result["advisory_clear"], False)

    async def test_owner_checks_ready_requires_named_effective_success_on_successful_pipeline(self):
        fixture = self.fixture
        fixture.current_pipeline["status"] = "success"
        fixture.current_jobs = [
            check(1, "sealed-extra", "failed", pipeline_value=fixture.current_pipeline, allow_failure=True),
            check(2, "other-advisory", "failed", pipeline_value=fixture.current_pipeline, allow_failure=True),
        ]
        fixture.current_triggers = [{
            **check(3, "deploy-extra", "success", pipeline_value=fixture.current_pipeline,
                    stage="deploy", allow_failure=True),
            "downstream_pipeline": {"id": 101, "status": "failed", "sha": SHA, "ref": MERGE_REQUEST_REF},
        }]
        result = await self.observe_mr_check()
        self.assertEqual(result["state"], "advisory_only")
        self.assertTrue(result["complete"])
        self.assertEqual(result["required"], [])
        self.assertEqual([(row["name"], row["status"], row["allow_failure"]) for row in result["advisory"]],
                         [("sealed-extra", "failed", True), ("other-advisory", "failed", True),
                          ("deploy-extra", "success", True)])
        self.assertIs(result["advisory_clear"], False)
        self.assertIs(result["owner_checks_ready"], False)
        self.assertEqual(result["job_states"], {"sealed-extra": {"id": 1, "status": "failed"},
                                                "other-advisory": {"id": 2, "status": "failed"}})
        self.assertIs(delivery_ci_owner_checks_ready(result, ("sealed-extra", "deploy-extra")), False)

        fixture.current_jobs[0]["status"] = "success"
        fixture.current_jobs[1]["status"] = "success"
        result = await self.observe_mr_check()
        self.assertIs(delivery_ci_owner_checks_ready(result, ("sealed-extra", "deploy-extra")), False)
        fixture.current_jobs[1]["status"] = "failed"
        fixture.current_triggers[0]["downstream_pipeline"]["status"] = "success"
        result = await self.observe_mr_check()
        self.assertIs(result["advisory_clear"], False)
        self.assertIs(result["owner_checks_ready"], False)
        self.assertIs(delivery_ci_owner_checks_ready(result, ("sealed-extra", "deploy-extra")), True)

        fixture.current_triggers[0]["status"] = "failed"
        result = await self.observe_mr_check()
        self.assertIs(delivery_ci_owner_checks_ready(result, ("sealed-extra", "deploy-extra")), False)
        self.assertIs(delivery_ci_owner_checks_ready(result, ("sealed-extra",)), True)
        self.assertIs(delivery_ci_owner_checks_ready(result, ("sealed-extra", "missing-extra")), False)

    async def test_owner_checks_ready_rejects_incomplete_duplicate_foreign_and_malformed(self):
        fixture = self.fixture
        fixture.current_pipeline["status"] = "success"
        fixture.current_jobs = [
            check(1, "sealed-extra", "success", pipeline_value=fixture.current_pipeline, allow_failure=True),
        ]
        fixture.current_triggers = [{
            **check(2, "deploy-extra", "success", pipeline_value=fixture.current_pipeline,
                    stage="deploy", allow_failure=True),
            "downstream_pipeline": {"id": 101, "status": "success", "sha": SHA, "ref": MERGE_REQUEST_REF},
        }]
        result = await self.observe_mr_check()
        required = ("sealed-extra", "deploy-extra")
        self.assertIs(delivery_ci_owner_checks_ready(result, required), True)
        self.assertIs(delivery_ci_owner_checks_ready({**result, "complete": False}, required), False)

        duplicate = json.loads(json.dumps(result))
        duplicate["advisory"].append({**duplicate["advisory"][0], "id": 99})
        self.assertIs(delivery_ci_owner_checks_ready(duplicate, required), False)

        foreign = json.loads(json.dumps(result))
        foreign["advisory"][0]["pipeline"]["id"] = PIPELINE + 1
        self.assertIs(delivery_ci_owner_checks_ready(foreign, required), False)

        malformed = json.loads(json.dumps(result))
        del malformed["advisory"][1]["downstream_pipeline"]
        self.assertIs(delivery_ci_owner_checks_ready(malformed, required), False)

        for status in ("pending", "running", "manual", "canceled", "failed", "skipped"):
            with self.subTest(status=status):
                rejected = json.loads(json.dumps(result))
                rejected["advisory"][0]["status"] = status
                self.assertIs(delivery_ci_owner_checks_ready(rejected, required), False)

        fixture.pipeline_head_sha = BASE
        pending = await self.observe_mr_check()
        self.assertEqual((pending["complete"], pending["owner_checks_ready"]), (False, False))

    async def test_owner_checks_ready_empty_requirements_require_valid_complete_nonempty_inventory(self):
        fixture = self.fixture
        fixture.current_pipeline["status"] = "failed"
        fixture.current_jobs = [
            check(1, "required-failed", "failed", pipeline_value=fixture.current_pipeline),
            check(2, "advisory-failed", "failed", pipeline_value=fixture.current_pipeline, allow_failure=True),
        ]
        result = await self.observe_mr_check()
        self.assertEqual((result["state"], result["complete"], result["owner_checks_ready"]),
                         ("failed", True, False))
        self.assertIs(delivery_ci_owner_checks_ready(result, ()), True)
        self.assertIs(delivery_ci_owner_checks_ready({**result, "complete": False}, ()), False)
        self.assertIs(
            delivery_ci_owner_checks_ready({**result, "required": [], "advisory": []}, ()), False,
        )
        malformed = json.loads(json.dumps(result))
        malformed["required"][0]["status"] = "unknown"
        self.assertIs(delivery_ci_owner_checks_ready(malformed, ()), False)

    async def test_owner_checks_ready_rejects_missing_or_mismatched_pipeline_identity(self):
        fixture = self.fixture
        fixture.current_pipeline["status"] = "success"
        fixture.current_jobs = [
            check(1, "sealed-extra", "success", pipeline_value=fixture.current_pipeline, allow_failure=True),
        ]
        result = await self.observe_mr_check()
        for required in ((), ("sealed-extra",)):
            with self.subTest(required=required):
                self.assertIs(delivery_ci_owner_checks_ready(result, required), True)
                for field, wrong in (("project_id", None), ("project_id", int(PROJECT) + 1),
                                     ("sha", None), ("sha", BASE)):
                    with self.subTest(field=field, wrong=wrong):
                        bad = json.loads(json.dumps(result))
                        if wrong is None:
                            del bad["pipeline"][field]
                        else:
                            bad["pipeline"][field] = wrong
                        self.assertIs(delivery_ci_owner_checks_ready(bad, required), False)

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
        self.assertEqual(observation["mr_id"], self.fixture.mr_id)
        self.assertIs(observation["draft"], False)
        self.assertEqual(observation["comparison"], {
            "base_sha": BASE, "base_pipeline_id": None, "state": "green",
            "checks": [], "degraded": [],
        })
        self.assertEqual(self.base_requests(), [])

    async def test_green_pipeline_does_not_imply_a_non_draft_merge_request(self):
        self.add_job(check(1, "server:test", "success", pipeline_value=self.fixture.current_pipeline))
        for value, expected in ((True, True), (None, None), ("false", None)):
            self.fixture.draft = value
            self.assertIs((await self.observe())["draft"], expected)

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
