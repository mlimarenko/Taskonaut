"""Synthetic transport for the guarded review-job adapter."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from app.connector_errors import ConnectorError
from app.integrations.gitlab import GitLab
from app.integrations.accounts import gitlab_connection
from pydantic_ai.exceptions import ToolFailed
from test_review_job_admission import SHA, fixture

from taskonaut.product_connector_execution import CanonicalConnectorExecution, _Invocation
from taskonaut.integrations.review_job_admission import REVIEW_JOB_OPERATION, validate_saved_review_job


class Lifecycle:
    def __init__(self):
        self.binding = SimpleNamespace(operation="gitlab_play_review_job")
        self.claimed = False
        self.observations = []
        self.ack = None

    async def prepare(self, before, desired):
        self.before, self.desired = before, desired

    async def claim(self, method, path, payload, *, params=None):
        if self.claimed:
            raise ToolFailed("Already claimed.")
        self.claimed = True
        self.dispatch = (method, path, payload, params)

    async def acknowledge(self, value):
        self.ack = value

    async def observe(self, outcome, basis, value):
        self.observations.append((outcome, basis, value))


class ReviewJobTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        _, _, self.saved = fixture()
        self.args = {"project_id": "7", "job_id": 12, "job_name": "review", "pipeline_id": 9,
                     "ref": "refs/merge-requests/4/head", "sha": SHA, "mr_iid": 4,
                     "source_branch": "feature", "default_branch": "main", "protected": False}
        self.config = gitlab_connection({"base_url": "https://git.example", "token": "fixture",
                                         "account_scope": "full"})
        self.effect = Lifecycle()
        self.client = GitLab(SimpleNamespace())
        self.client.lifecycle = self.effect
        self.client.request = _Invocation(None, None, recheck=False, effect=self.effect).guarded(self.client.request)
        self.calls = []
        self.mode = "success"
        self.played = False

        def respond(request):
            self.calls.append((request.method, request.url.path, request.content))
            path = request.url.path.removeprefix("/api/v4")
            if request.method == "POST":
                self.played = True
                if self.mode == "lost":
                    raise httpx.ReadTimeout("lost", request=request)
                value = self.job("pending")
                if self.mode == "wrong_ack":
                    value["pipeline"]["id"] = 10
                return httpx.Response(200, json=value)
            if path == "/projects/7":
                return httpx.Response(200, json=self.saved["project"])
            if path == "/projects/7/merge_requests/4":
                return httpx.Response(200, json={**self.saved["mr"], "id": 40, "title": "review",
                                               "description": None, "updated_at": "2026-01-01T00:00:00Z"})
            if path == "/projects/7/repository/branches/feature":
                return httpx.Response(200, json={**self.saved["branch"], "commit": {"id": SHA}})
            if path == "/projects/7/pipelines/9":
                return httpx.Response(200, json={**self.saved["mr"]["head_pipeline"], "project_id": 7})
            if path == "/projects/7/jobs/12":
                return httpx.Response(200, json=self.job("pending" if self.played else "manual"))
            raise AssertionError(path)

        original = httpx.AsyncClient
        patcher = patch("app.integrations.gitlab.httpx.AsyncClient",
                        side_effect=lambda **kw: original(transport=httpx.MockTransport(respond), **kw))
        patcher.start()
        self.addCleanup(patcher.stop)

    def job(self, status):
        return {"id": 12, "name": "review" if self.mode != "wrong_job" else "other", "status": status,
                "ref": self.args["ref"], "commit": {"id": SHA}, "pipeline": {
                    "id": 9, "project_id": 7, "ref": self.args["ref"], "sha": SHA},
                "web_url": "https://git.example/group/project/-/jobs/12"}

    async def play(self):
        return await self.client.play_review_job(self.args, self.config, instance_id="instance")

    def posts(self):
        return [call for call in self.calls if call[0] == "POST"]

    async def test_exact_job_sends_one_empty_post_and_retains_ack(self):
        result = await self.play()
        self.assertEqual(result["attribution"], "own_acknowledgement")
        self.assertEqual(self.effect.ack["pipeline_id"], 9)
        self.assertEqual(self.posts(), [("POST", "/api/v4/projects/7/jobs/12/play", b"")])
        self.assertEqual(self.effect.dispatch, ("POST", "/projects/7/jobs/12/play", {}, None))
        self.assertEqual(self.effect.observations[-1][0], "confirmed")

    async def test_mismatched_job_or_protected_branch_never_posts(self):
        for mode in ("wrong_job", "protected"):
            self.mode = mode
            self.saved["branch"]["protected"] = mode == "protected"
            with self.subTest(mode=mode), self.assertRaises(ConnectorError):
                await self.play()
            self.assertEqual(self.posts(), [])

    async def test_lost_response_never_resends_or_attributes(self):
        self.mode = "lost"
        with self.assertRaises(ConnectorError):
            await self.play()
        self.assertIsNone(self.effect.ack)
        self.assertEqual(self.effect.observations[-1][0], "unknown")
        self.played = False
        with self.assertRaises(ToolFailed):
            await self.play()
        self.assertEqual(len(self.posts()), 1)

    async def test_wrong_acknowledgement_is_unknown(self):
        self.mode = "wrong_ack"
        with self.assertRaises(ConnectorError):
            await self.play()
        self.assertIsNone(self.effect.ack)
        self.assertEqual(self.effect.observations[-1][0], "unknown")
        self.assertEqual(len(self.posts()), 1)

    async def test_model_and_changed_host_arguments_are_refused_before_transport(self):
        executor = CanonicalConnectorExecution(SimpleNamespace())
        with self.assertRaises(PermissionError):
            await executor.tool(object(), object(), REVIEW_JOB_OPERATION, self.args, ctx=object())
        definition, node, saved = fixture()
        admitted = validate_saved_review_job(node, definition, saved)
        executor._review_job_admission = AsyncMock(return_value=admitted)
        executor._host_request = lambda *_: ("name", {**self.args, "job_name": "other"})
        with self.assertRaises(PermissionError):
            await executor.tool(object(), SimpleNamespace(kind="gitlab", id="grant"), REVIEW_JOB_OPERATION, self.args,
                                host_invocation=SimpleNamespace(run_id="r", call_id="v", input_id="i"))
        self.assertEqual(self.posts(), [])

    async def test_reconciliation_never_attributes_without_own_ack(self):
        desired = {key: self.args[key] for key in ("project_id", "job_id", "pipeline_id", "job_name", "ref", "sha")}
        result = await self.client.reconcile(REVIEW_JOB_OPERATION, {"desired": desired}, None, credentials=self.config)
        self.assertEqual(result, ("unknown", "insufficient_evidence", None))
        self.assertEqual(self.calls, [])
