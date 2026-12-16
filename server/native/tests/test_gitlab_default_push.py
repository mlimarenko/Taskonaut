import hashlib
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from app.connector_errors import ConnectorError
from app.gitlab import GitLab, Merge


HEAD, BASE, MERGE = "a" * 40, "b" * 40, "c" * 40
BODY = b"workflow: rules\n"
CREDS = {"base_url": "https://git.example", "token": "fixture", "account_scope": "full"}


class Fixture:
    def __init__(self):
        self.pipeline = {"id": 5, "project_id": 1, "sha": MERGE, "ref": "main", "source": "push",
                         "status": "success", "web_url": "https://git.example/p/5",
                         "updated_at": "2026-01-01T00:00:00Z"}
        self.jobs = [{"id": 9, "name": "build", "stage": "test", "status": "success",
                      "allow_failure": False, "pipeline": {"id": 5, "project_id": 1,
                      "sha": MERGE, "ref": "main"}, "started_at": None, "finished_at": None}]
        self.bridges = []
        self.job_header = ""
        self.bridge_header = ""
        self.head = MERGE
        self.mr_sha = HEAD
        self.base = BASE
        self.source_body = BODY
        self.default = "main"
        self.protected = True
        self.pipeline_list = True
        self.state = "opened"
        self.requests = []

    def __call__(self, request):
        path = request.url.path.removeprefix("/api/v4")
        self.requests.append((request.method, path))
        if path == "/projects/1":
            return httpx.Response(200, json={"id": 1, "default_branch": self.default})
        if path == "/projects/1/merge_requests/7":
            return httpx.Response(200, json={"id": 14, "iid": 7, "project_id": 1,
                "source_project_id": 1, "target_project_id": 1, "state": self.state, "sha": self.mr_sha,
                "source_branch": "feature", "target_branch": "main", "head_pipeline": None,
                "diff_refs": {"base_sha": BASE, "head_sha": HEAD},
                "web_url": "https://git.example/mr/7", "title": "Change", "description": "",
                "updated_at": "2026-01-01T00:00:00Z", "merge_commit_sha": MERGE})
        if path == "/projects/1/merge_requests/7/merge" and request.method == "PUT":
            self.state = "merged"
            return self(request_copy(request, "/api/v4/projects/1/merge_requests/7"))
        if path == "/projects/1/repository/branches/main":
            return httpx.Response(200, json={"name": "main", "protected": self.protected,
                                             "commit": {"id": self.base}})
        if path.startswith("/projects/1/repository/files/"):
            return httpx.Response(200, content=BODY if request.url.params["ref"] == BASE else self.source_body)
        if path == "/projects/1/repository/commits/main":
            return httpx.Response(200, json={"id": self.head})
        if path == "/projects/1/pipelines":
            return httpx.Response(200, json=[self.pipeline] if self.pipeline_list else [],
                                  headers={"x-next-page": ""})
        if path == "/projects/1/pipelines/5":
            return httpx.Response(200, json=self.pipeline)
        if path == "/projects/1/pipelines/5/jobs":
            return httpx.Response(200, json=self.jobs, headers={"x-next-page": self.job_header}
                                  if self.job_header is not None else {})
        if path == "/projects/1/pipelines/5/trigger_jobs":
            return httpx.Response(200, json=self.bridges, headers={"x-next-page": self.bridge_header}
                                  if self.bridge_header is not None else {})
        raise AssertionError((request.method, path))


def request_copy(request, path):
    return httpx.Request("GET", "https://git.example" + path)


class DefaultPushConnectorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fixture = Fixture()
        original = httpx.AsyncClient
        patcher = patch("app.gitlab.httpx.AsyncClient", side_effect=lambda **kw:
                        original(transport=httpx.MockTransport(self.fixture), **kw))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.gitlab = GitLab(SimpleNamespace())

    async def preflight(self):
        return await self.gitlab.default_push_preflight(
            "1", 7, 14, "feature", "main", HEAD, BASE, ".gitlab-ci.yml",
            hashlib.sha256(BODY).hexdigest(), credentials=CREDS)

    async def test_preflight_validates_real_provider_reads(self):
        result = await self.preflight()
        self.assertEqual(result["merge_request"]["pipeline_id"], None)
        self.assertEqual(result["merge_request"]["diff_refs"], {"base_sha": BASE, "head_sha": HEAD})
        for attr, bad in (("mr_sha", MERGE), ("base", HEAD), ("default", "other"),
                          ("protected", False), ("source_body", b"changed")):
            with self.subTest(attr=attr):
                original = getattr(self.fixture, attr)
                setattr(self.fixture, attr, bad)
                with self.assertRaises(ConnectorError):
                    await self.preflight()
                setattr(self.fixture, attr, original)

    async def test_observation_success_and_invalid_inventory(self):
        observation = await self.gitlab.observe_default_branch_push("1", MERGE, "main", credentials=CREDS)
        self.assertEqual(observation["jobs"][0]["id"], 9)
        for attr, bad in (("pipeline_list", False), ("head", HEAD), ("job_header", None),
                          ("bridge_header", None), ("jobs", [])):
            with self.subTest(attr=attr):
                original = getattr(self.fixture, attr)
                setattr(self.fixture, attr, bad)
                with self.assertRaises(ConnectorError):
                    await self.gitlab.observe_default_branch_push("1", MERGE, "main", credentials=CREDS)
                setattr(self.fixture, attr, original)
        self.fixture.pipeline["status"] = "running"
        self.assertEqual((await self.gitlab.observe_default_branch_push("1", MERGE, "main", credentials=CREDS))["pipeline"]["status"], "running")
        self.fixture.pipeline["status"] = "success"
        self.fixture.jobs[0]["status"] = "failed"
        self.assertEqual((await self.gitlab.observe_default_branch_push("1", MERGE, "main", credentials=CREDS))["jobs"][0]["status"], "failed")
        self.fixture.jobs[0]["status"] = "success"
        self.fixture.bridges = [{**self.fixture.jobs[0], "id": 10, "name": "trigger"}]
        with self.assertRaises(ConnectorError):
            await self.gitlab.observe_default_branch_push("1", MERGE, "main", credentials=CREDS)
        self.fixture.bridges = []
        self.fixture.pipeline["sha"] = HEAD
        with self.assertRaises(ConnectorError):
            await self.gitlab.observe_default_branch_push("1", MERGE, "main", credentials=CREDS)
        self.assertTrue(all(method == "GET" for method, _ in self.fixture.requests))

    async def test_missing_pipeline_requires_sealed_continuation(self):
        args = Merge(project_id="1", iid=7, sha=HEAD, ref="feature", source="merge_request_event",
                     target_branch="main", pipeline_id=None).model_dump()
        with self.assertRaises(ConnectorError):
            await self.gitlab.publication_checks(args, self.gitlab.configuration(CREDS))

        push = SimpleNamespace(kind="default_branch_push", target_branch="main", base_sha=BASE,
                               ci_config_path=".gitlab-ci.yml", ci_config_digest=hashlib.sha256(BODY).hexdigest())
        policy = SimpleNamespace(kind="delivery", project_id="1", target_branch="main",
            pipeline_source="merge_request_event", expected_target_protected=True, default_branch_push=push,
            external_decision=None, advisory_ci=None, extra_required_checks=())
        contract = SimpleNamespace(terms=SimpleNamespace(acceptance_policy=policy))
        subject = SimpleNamespace(kind="delivery", project_id="1", iid=7, mr_id=14, source_branch="feature",
            target_branch="main", sha=HEAD, base_sha=BASE, pipeline_id=None, pipeline_source="merge_request_event",
            grant_id="grant", target_protected=True)
        scope = SimpleNamespace(turn_id="turn", goal_contract=contract)
        submission = SimpleNamespace(scope=scope, input_id="input", candidate=SimpleNamespace(subject=subject))
        binding = SimpleNamespace(operation="gitlab_merge_merge_request", input_turn_id="turn", input_id="input",
            grant_id="grant", scope=SimpleNamespace(graph=None, acceptance_continuation_id="submission",
                                                     goal_contract=contract))
        lifecycle = SimpleNamespace(binding=binding, acceptance_submission=submission,
                                    prepare=AsyncMock(), acknowledge=AsyncMock(), observe=AsyncMock())
        self.gitlab.lifecycle = lifecycle
        result = await self.gitlab.publication_checks(args, self.gitlab.configuration(CREDS))
        self.assertEqual(result["base_sha"], BASE)
        policy.extra_required_checks = ("security",)
        with self.assertRaises(ConnectorError):
            await self.gitlab.publication_checks(args, self.gitlab.configuration(CREDS))
        policy.extra_required_checks = ()
        push.target_branch = "other"
        with self.assertRaises(ConnectorError):
            await self.gitlab.publication_checks(args, self.gitlab.configuration(CREDS))
        push.target_branch = "main"
        result = await self.gitlab.publish(
            "gitlab_merge_merge_request", args, "PUT", "/projects/1/merge_requests/7/merge",
            {"sha": HEAD}, self.gitlab.configuration(CREDS),
        )
        self.assertEqual(result["merge_commit_sha"], MERGE)
        self.assertEqual(lifecycle.prepare.await_args.args[0]["final_diff_refs"],
                         {"base_sha": BASE, "head_sha": HEAD})
        self.assertEqual(sum(method == "PUT" for method, _ in self.fixture.requests), 1)
