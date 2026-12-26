"""Provider-side guarded default-push job play."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from app.connector_errors import ConnectorError
from app.integrations.gitlab import PUSH_JOB_OPERATION, TOOLS, GitLab, PushJobRequest, push_inventory_digest
from app.integrations.accounts import gitlab_connection
from pydantic import ValidationError
from test_review_job_transport import Lifecycle

from taskonaut.product_connector_execution import _Invocation

SHA = "a" * 40


class PushJobTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.args = {"project_id": "7", "job_id": 12, "job_name": "check", "pipeline_id": 9,
                     "ref": "main", "sha": SHA}
        self.config = gitlab_connection({"base_url": "https://git.example", "token": "fixture",
                                         "account_scope": "full"})
        self.effect = Lifecycle()
        self.effect.binding.operation = PUSH_JOB_OPERATION
        self.client = GitLab(SimpleNamespace())
        self.client.lifecycle = self.effect
        self.client.request = _Invocation(None, None, recheck=False, effect=self.effect).guarded(self.client.request)
        self.mode = ""
        self.build = {**self.check(), "id": 11, "name": "build", "allow_failure": False, "status": "success"}
        self.args["inventory_digest"] = push_inventory_digest({
            "pipeline": self.pipeline(), "jobs": [self.build, self.check()], "trigger_jobs": [],
        })
        self.played = False
        self.posts = []

        def respond(request):
            path = request.url.path.removeprefix("/api/v4")
            if request.method == "POST":
                self.posts.append(path)
                self.played = True
                if self.mode == "lost":
                    raise httpx.ReadTimeout("lost", request=request)
                return httpx.Response(200, json=self.job("pending"))
            if path == "/projects/7":
                value = {"id": 7, "default_branch": "other" if self.mode == "project" else "main"}
            elif path == "/projects/7/repository/branches/main":
                value = {"name": "main", "protected": self.mode != "branch", "commit": {"id": SHA}}
            elif path == "/projects/7/pipelines":
                value = [self.pipeline()]
                if self.mode == "duplicate_pipeline":
                    value.append({**self.pipeline(), "id": 10})
            elif path == "/projects/7/pipelines/9":
                value = self.pipeline()
            elif path == "/projects/7/pipelines/9/jobs":
                build = dict(self.build)
                if self.mode == "build_failed":
                    build["status"] = "failed"
                if self.mode == "build_replaced":
                    build["id"] = 14
                value = [self.check(), build]
            elif path == "/projects/7/pipelines/9/trigger_jobs":
                value = []
                if self.mode == "bridge":
                    value = [{**self.check(), "id": 13, "downstream_pipeline": None}]
            elif path == "/projects/7/jobs/12":
                if self.played and self.mode == "readback":
                    return httpx.Response(503, json={"message": "unavailable"})
                value = self.job("pending" if self.played else "manual")
            else:
                raise AssertionError(path)
            return httpx.Response(200, json=value, headers={"x-next-page": ""})

        original = httpx.AsyncClient
        patcher = patch("app.integrations.gitlab.httpx.AsyncClient",
                        side_effect=lambda **kw: original(transport=httpx.MockTransport(respond), **kw))
        patcher.start()
        self.addCleanup(patcher.stop)

    def pipeline(self):
        return {"id": 9, "project_id": 7, "sha": SHA, "ref": "main", "source": "push",
                "status": "manual", "updated_at": "2026-01-01T00:00:00Z", "web_url": "https://git.example/p/9"}

    def check(self):
        value = {"id": 12, "name": "check", "stage": "test", "status": "manual", "allow_failure": True,
                 "started_at": None, "finished_at": None,
                 "pipeline": {"id": 9, "project_id": 7, "sha": SHA, "ref": "main"}}
        if self.mode == "inventory_timestamp":
            del value["started_at"]
        if self.mode == "inventory_started":
            value["started_at"] = "2026-01-01T00:00:00Z"
        return value

    def job(self, status):
        value = {"id": 12, "name": "other" if self.mode == "job" else "check", "status": status,
                 "ref": "main", "commit": {"id": SHA}, "pipeline": {
                     "id": 9, "project_id": 7, "ref": "main", "sha": SHA},
                 "started_at": None, "finished_at": None, "web_url": "https://git.example/group/p/-/jobs/12"}
        if self.mode == "job_timestamp":
            del value["finished_at"]
        return value

    async def play(self):
        return await self.client.play_push_job(self.args, self.config, instance_id="instance")

    async def test_dispatch_and_host_only_contract(self):
        result = await self.play()
        self.assertEqual(result["attribution"], "own_acknowledgement")
        self.assertEqual(self.posts, ["/projects/7/jobs/12/play"])
        self.assertEqual(self.effect.observations[-1][0], "confirmed")
        descriptor = TOOLS[PUSH_JOB_OPERATION]
        self.assertTrue(descriptor.write)
        self.assertEqual(descriptor.effect, "deploy")
        self.assertFalse(descriptor.remote_inference)
        with self.assertRaises(ConnectorError):
            await self.client.call(PUSH_JOB_OPERATION, self.args, instance_id="instance", credentials=self.config)
        with self.assertRaises(ValidationError):
            PushJobRequest.model_validate({**self.args, "project_id": 7})
        with self.assertRaises(ValidationError):
            PushJobRequest.model_validate({**self.args, "extra": True})

    async def test_lifecycle_and_raw_play_are_required_guards(self):
        self.client.lifecycle = None
        with self.assertRaises(ConnectorError):
            await self.play()
        self.client.lifecycle = self.effect
        with self.assertRaises(ConnectorError):
            await self.client.api_call("gitlab_api_write", {
                "path": "/projects/7/jobs/12/play", "method": "POST", "params": {}, "body": None,
            }, self.config)
        self.assertEqual(self.posts, [])

    async def test_drift_never_posts(self):
        for mode in ("project", "branch", "duplicate_pipeline", "bridge", "job", "build_failed", "build_replaced",
                     "inventory_timestamp", "inventory_started", "job_timestamp"):
            with self.subTest(mode=mode):
                self.mode = mode
                with self.assertRaises(ConnectorError) as error:
                    await self.play()
                self.assertEqual(error.exception.code, "stale_before_image")
                self.assertEqual(self.posts, [])

    async def test_lost_post_is_unknown(self):
        for mode in ("lost", "readback"):
            with self.subTest(mode=mode):
                self.mode = mode
                self.played = False
                self.posts.clear()
                self.effect.claimed = False
                with self.assertRaises(ConnectorError) as error:
                    await self.play()
                self.assertEqual(error.exception.code, "outcome_unknown")
                self.assertEqual(len(self.posts), 1)
                self.assertEqual(self.effect.observations[-1][0], "unknown")
