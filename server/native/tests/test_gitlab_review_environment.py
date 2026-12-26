"""Exact GitLab review environment observation through the account adapter."""

import copy
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from app.connector_errors import ConnectorError
from app.integrations.gitlab import GitLab
from pydantic import ValidationError

SHA = "a" * 40
REF = "refs/merge-requests/4/head"


class ReviewEnvironmentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        async def credentials(_):
            return {"base_url": "https://git.example.test", "token": "fixture", "account_scope": "full"}

        self.client = GitLab(SimpleNamespace(credentials=credentials))
        self.args = {"project_id": "7", "environment_id": 20, "environment_name": "review/feature",
                     "job_id": 12, "job_name": "review", "pipeline_id": 9, "sha": SHA, "ref": REF,
                     "expected_origin": "https://review.example.test"}
        self.environment = {"id": 20, "name": "review/feature", "state": "available",
                            "external_url": "https://review.example.test/app",
                            "last_deployment": {"id": 21, "status": "success"}}
        pipeline = {"id": 9, "project_id": 7, "sha": SHA, "ref": REF}
        self.job = {"id": 12, "name": "review", "status": "success", "ref": REF,
                    "commit": {"id": SHA}, "pipeline": pipeline,
                    "web_url": "https://git.example.test/group/project/-/jobs/12"}
        self.deployment = {"id": 21, "status": "success", "sha": SHA, "ref": REF,
                           "environment": {"id": 20, "name": "review/feature",
                                           "external_url": "https://review.example.test/app"},
                           "deployable": copy.deepcopy(self.job)}
        self.calls = []
        self.environment_reads = 0
        self.changed_on_reread = False

        def respond(request):
            self.calls.append((request.method, request.url.host, request.url.path, dict(request.url.params)))
            self.assertEqual(request.headers["PRIVATE-TOKEN"], "fixture")
            self.assertEqual(request.url.host, "git.example.test")
            if request.url.path.endswith("/environments/20"):
                self.environment_reads += 1
                result = copy.deepcopy(self.environment)
                if self.changed_on_reread and self.environment_reads == 2:
                    result["last_deployment"]["id"] = 22
                return httpx.Response(200, json=result)
            if request.url.path.endswith("/deployments"):
                return httpx.Response(200, json=[self.deployment])
            if request.url.path.endswith("/jobs/12"):
                return httpx.Response(200, json=self.job)
            raise AssertionError(request.url.path)

        original = httpx.AsyncClient
        patcher = patch("app.integrations.gitlab.httpx.AsyncClient",
                        side_effect=lambda **kw: original(transport=httpx.MockTransport(respond), **kw))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def observe(self):
        return await self.client.call("gitlab_review_environment", self.args, instance_id="instance")

    async def test_exact_current_deployment_and_url_are_observed_only(self):
        result = await self.observe()
        self.assertEqual(result, {"project_id": 7, "environment_id": 20, "environment_name": "review/feature",
                                  "deployment_id": 21, "job_id": 12, "job_name": "review", "pipeline_id": 9,
                                  "sha": SHA, "ref": REF, "external_url": "https://review.example.test/app",
                                  "url_authority": "observed_only"})
        self.assertEqual([call[2] for call in self.calls], [
            "/api/v4/projects/7/environments/20", "/api/v4/projects/7/jobs/12",
            "/api/v4/projects/7/environments/20", "/api/v4/projects/7/deployments",
        ])
        self.assertEqual(self.calls[-1][3], {"environment": "review/feature", "order_by": "id",
                                             "sort": "desc", "per_page": "1"})
        self.assertTrue(all(call[0] == "GET" and call[1] == "git.example.test" for call in self.calls))

    async def test_stale_mismatched_and_non_success_deployments_are_refused(self):
        cases = [
            ("environment", "state", "stopped"),
            ("environment", "name", "review/other"),
            ("deployment", "id", 22),
            ("deployment", "status", "running"),
            ("deployment", "sha", "b" * 40),
            ("deployment", "ref", "main"),
            ("deployable", "id", 13),
            ("deployable", "name", "other"),
            ("deployable", "ref", "main"),
            ("deployable", "commit", {"id": "b" * 40}),
            ("deployable", "web_url", None),
            ("pipeline", "id", 10),
            ("pipeline", "project_id", 8),
            ("job", "status", "failed"),
            ("job", "name", "other"),
            ("job", "ref", "main"),
        ]
        for owner, field, value in cases:
            with self.subTest(owner=owner, field=field):
                environment, deployment, job = copy.deepcopy((self.environment, self.deployment, self.job))
                targets = {"environment": self.environment, "deployment": self.deployment,
                           "deployable": self.deployment["deployable"],
                           "pipeline": self.deployment["deployable"]["pipeline"], "job": self.job}
                targets[owner][field] = value
                with self.assertRaises(ConnectorError):
                    await self.observe()
                self.environment, self.deployment, self.job = environment, deployment, job
        self.changed_on_reread = True
        self.environment_reads = 0
        with self.assertRaises(ConnectorError):
            await self.observe()

    async def test_last_success_cannot_hide_a_newer_running_deployment(self):
        self.deployment["id"] = 22
        self.deployment["status"] = "running"
        with self.assertRaises(ConnectorError):
            await self.observe()
        self.assertEqual(self.environment_reads, 2)
        self.assertEqual(self.calls[-1][2], "/api/v4/projects/7/deployments")

    async def test_final_deployment_environment_url_must_match(self):
        self.deployment["environment"]["external_url"] = "https://review.example.test/other"
        with self.assertRaises(ConnectorError):
            await self.observe()
        self.assertEqual(self.environment_reads, 2)

    async def test_refs_and_urls_are_bounded(self):
        self.args["ref"] = "bad ref"
        with self.assertRaises(ValidationError):
            await self.observe()
        self.assertEqual(self.calls, [])
        self.args["ref"] = REF
        self.environment["external_url"] = "https://review.example.test/" + "a" * 4096
        with self.assertRaises(ConnectorError):
            await self.observe()

    async def test_job_sha_mismatch_is_refused(self):
        self.job["commit"]["id"] = "b" * 40
        self.job["pipeline"]["sha"] = "b" * 40
        with self.assertRaises(ConnectorError):
            await self.observe()

    async def test_unqualified_and_mismatched_origins_are_refused(self):
        for url in ("http://review.example.test/app", "/app", "https://other.example.test/app",
                    "https://review.example.test.evil/app", "https://user@review.example.test/app",
                    "https://review.example.test/app?secret=value"):
            with self.subTest(url=url):
                self.environment["external_url"] = url
                with self.assertRaises(ConnectorError):
                    await self.observe()
