"""One CI job record through the canonical catalog and the scoped model path.

GitLab identifies the owning project on the nested pipeline object, never at the
top level. The read stays a narrow metadata projection of the requested job, and
the synthetic model fixture proves a final answer can use that saved source.
"""

import hashlib
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import test_gitlab_account_authority
from app.connector_errors import ConnectorError
from app.integrations.gitlab import source_capture
from native.tests.connection_instances import catalog_grants
from pydantic import ValidationError
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel
from sqlalchemy import select

from taskonaut.agent_graph_contracts import AgentEdge, AgentGraphDefinition, DeterministicNode
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.api_views import WorkSourceCoordinates
from taskonaut.connection_policy import ConnectionPolicy
from taskonaut.connections import SelectedConnection, admitted_catalog_operation
from taskonaut.contracts import RunScope
from taskonaut.default_workflow import build_default_workflow
from taskonaut.models import Artifact, Turn
from taskonaut.source_captures import SourceCaptures
from taskonaut.storage import ObjectStore

SHA = "a" * 40
JOB = 275157
PIPELINE = 9
PROJECT = 2
LINK = "https://git.example.test/installation/group/project/-/jobs/275157"
ARTIFACT = b'{"revision":"example"}\n'
ARTIFACT_PATH = "out/release.json"
PROMOTION_PATH = ".ci/promotions/server.json"
REPOSITORY = "registry.example.test:4567/group/project/server"
RELEASE = REPOSITORY + ":1.2.3-rc.9"
DIGEST = "sha256:" + "b" * 64


class GitLabJobReadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await test_gitlab_account_authority.AccountAuthorityTests.asyncSetUp(self)
        self.database.settings.artifact_bucket = ""
        self.client_patch.stop()
        self.job_mode = "valid"
        self.job_overrides = {}
        self.promotion = json.dumps({
            "repository": REPOSITORY, "digest": DIGEST, "release_ref": RELEASE, "promoted_tags": "1.2.3-rc.9",
        }).encode()
        self.deployment_pipeline_headers = {}
        self.deployment_jobs_headers = {"x-next-page": ""}
        self.deployment_second_page = None
        self.deployment_second_page_headers = {"x-next-page": ""}
        self.deployment_artifact = ARTIFACT
        self.deployment_artifact_status = 200
        self.deployment_artifact_headers = {}
        self.deployment_artifact_response = None
        self.reset_deployment()

        def respond(request):
            self.calls.append((request.method, request.url.path, dict(request.url.params)))
            self.assertEqual(request.url.host, "git.example.test")
            self.assertEqual(request.headers["PRIVATE-TOKEN"], self.credential)
            path = request.url.path.removeprefix("/installation/api/v4")
            if path == f"/projects/{PROJECT}/jobs/{JOB}" and request.method == "GET":
                job = self.job_record(LINK)
                job.update(self.job_overrides)
                pipeline = job["pipeline"]
                if self.job_mode == "wrong_job":
                    job["id"] = JOB + 1
                elif self.job_mode == "wrong_project":
                    pipeline["project_id"] = PROJECT + 1
                elif self.job_mode == "string_project":
                    pipeline["project_id"] = str(PROJECT)
                elif self.job_mode == "missing_pipeline":
                    job.pop("pipeline")
                elif self.job_mode == "bad_status":
                    job["status"] = "queued-ish"
                elif self.job_mode == "bad_sha":
                    job["commit"]["id"] = "z" * 40
                elif self.job_mode == "sha_mismatch":
                    pipeline["sha"] = "b" * 40
                elif self.job_mode == "missing_pipeline_sha":
                    pipeline.pop("sha")
                elif self.job_mode == "ref_mismatch":
                    pipeline["ref"] = "other"
                elif self.job_mode == "missing_pipeline_ref":
                    pipeline.pop("ref")
                elif self.job_mode == "bad_name":
                    job["name"] = " \n"
                elif self.job_mode == "missing_name":
                    job.pop("name")
                elif self.job_mode == "bad_ref":
                    job["ref"] = ""
                    pipeline["ref"] = ""
                elif self.job_mode == "bad_pipeline_id":
                    pipeline["id"] = True
                elif self.job_mode == "missing_pipeline_id":
                    pipeline.pop("id")
                elif self.job_mode == "other_origin":
                    job["web_url"] = LINK.replace("git.example.test", "evil.example.test")
                elif self.job_mode == "credentials":
                    job["web_url"] = LINK.replace("https://", "https://user:pass@")
                elif self.job_mode == "fragment":
                    job["web_url"] = LINK + "#fragment"
                elif self.job_mode == "query":
                    job["web_url"] = LINK + "?trace=true"
                elif self.job_mode == "other_job_url":
                    job["web_url"] = LINK.replace(f"/jobs/{JOB}", f"/jobs/{JOB + 1}")
                elif self.job_mode == "outside_prefix":
                    job["web_url"] = LINK.replace("/installation/", "/other/")
                elif self.job_mode == "provider_project":
                    # The documented job response carries this boolean scope flag.
                    job["project"] = {"ci_job_token_scope_enabled": False}
                elif self.job_mode == "credential_in_message":
                    job["project"] = {"ci_job_token_scope_enabled": False}
                    job["commit"]["message"] = f"ref {self.credential} for review"
                elif self.job_mode in ("promotion", "promotion_failed", "promotion_tag"):
                    job.update(name="rc:promote", tag=self.job_mode == "promotion_tag")
                    if self.job_mode == "promotion_failed":
                        job["status"] = "failed"
                elif self.job_mode == "allow_failure_true":
                    job["allow_failure"] = True
                elif self.job_mode == "allow_failure_false":
                    job["allow_failure"] = False
                elif self.job_mode == "allow_failure_string":
                    job["allow_failure"] = "false"
                elif self.job_mode == "allow_failure_number":
                    job["allow_failure"] = 1
                elif self.job_mode == "allow_failure_null":
                    job["allow_failure"] = None
                return httpx.Response(200, json=job)
            if path == f"/projects/{PROJECT}/jobs/{JOB}/artifacts/{PROMOTION_PATH}" and request.method == "GET":
                return httpx.Response(200, content=self.promotion)
            if path == f"/projects/{PROJECT}/pipelines/{PIPELINE}" and request.method == "GET":
                return httpx.Response(200, json=self.deployment_pipeline, headers=self.deployment_pipeline_headers)
            if path == f"/projects/{PROJECT}/pipelines/{PIPELINE}/jobs" and request.method == "GET":
                page = request.url.params.get("page", "1")
                rows = self.deployment_jobs if page == "1" else self.deployment_second_page
                headers = self.deployment_jobs_headers if page == "1" else self.deployment_second_page_headers
                return httpx.Response(200, json=rows if rows is not None else [], headers=headers)
            if path == f"/projects/{PROJECT}/jobs/{JOB}/artifacts/{ARTIFACT_PATH}" and request.method == "GET":
                if self.deployment_artifact_response is not None:
                    return self.deployment_artifact_response
                return httpx.Response(self.deployment_artifact_status, content=self.deployment_artifact,
                                      headers=self.deployment_artifact_headers)
            raise AssertionError(f"Unexpected synthetic GitLab request: {request.method} {path}")

        transport = httpx.MockTransport(respond)
        patcher = patch("app.integrations.gitlab.httpx.AsyncClient",
                        side_effect=lambda **kw: self.original_client(transport=transport, **kw))
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def job_record(link):
        pipeline = {"id": 9, "iid": 3, "project_id": PROJECT, "sha": SHA,
                    "ref": "main", "status": "success", "source": "push"}
        return {"id": JOB, "status": "success", "stage": "test", "name": "pytest",
                "ref": "main", "commit": {"id": SHA}, "pipeline": pipeline,
                "web_url": link}

    def reset_deployment(self):
        self.deployment_pipeline = {
            "id": PIPELINE, "project_id": PROJECT, "sha": SHA, "ref": "main", "source": "push",
            "status": "success", "web_url": "https://git.example.test/installation/pipelines/9",
            "updated_at": "2026-01-01T00:00:00Z",
        }
        job = self.job_record(LINK)
        job.update({"tag": False, "retried": False, "allow_failure": False})
        self.deployment_jobs = [job]
        self.deployment_second_page = None
        self.deployment_second_page_headers = {"x-next-page": ""}
        self.deployment_pipeline_headers = {}
        self.deployment_jobs_headers = {"x-next-page": ""}
        self.deployment_artifact = ARTIFACT
        self.deployment_artifact_status = 200
        self.deployment_artifact_headers = {}
        self.deployment_artifact_response = None

    async def read_deployment_artifact(self, *, authorize=None, credentials=None, **overrides):
        arguments = {
            "project_id": str(PROJECT), "pipeline_id": PIPELINE, "sha": SHA, "ref": "main",
            "job_name": "pytest", "artifact_path": ARTIFACT_PATH,
        }
        arguments.update(overrides)

        async def allow():
            return None

        guard = allow if authorize is None else authorize
        return await self.service.execution.call(
            lambda bound: bound.gitlab.read_deployment_artifact(
                arguments["project_id"], arguments["pipeline_id"], arguments["sha"], arguments["ref"],
                arguments["job_name"], arguments["artifact_path"],
                credentials=self.saved if credentials is None else credentials,
            ), authorize=guard, recheck=True,
        )

    def artifact_calls(self):
        return [call for call in self.calls if "/artifacts/" in call[1]]

    def job_calls(self):
        return [call for call in self.calls if "/jobs/" in call[1]]

    async def test_single_job_uses_the_nested_pipeline_project(self):
        result = await self.service.connectors.gitlab.call(
            "gitlab_job", {"project_id": str(PROJECT), "job_id": JOB}, instance_id=self.gitlab)
        self.assertEqual(result, {"id": JOB, "project_id": PROJECT, "status": "success",
                                  "name": "pytest", "pipeline_id": 9, "ref": "main",
                                  "sha": SHA, "web_url": LINK})
        self.assertEqual(self.job_calls(), [
            ("GET", f"/installation/api/v4/projects/{PROJECT}/jobs/{JOB}", {}),
        ])
        self.assertFalse(any(call[1].endswith("/trace") for call in self.calls))

    def promotion_args(self, **overrides):
        return {
            "project_id": str(PROJECT), "job_id": JOB, "job_name": "rc:promote",
            "pipeline_id": 9, "sha": SHA, "ref": "main", "artifact_key": "server",
            "release_ref": RELEASE, **overrides,
        }

    async def test_promotion_reads_exact_job_and_only_its_bounded_receipt(self):
        self.job_mode = "promotion"
        result = await self.service.connectors.gitlab.call(
            "gitlab_promotion_receipt", self.promotion_args(), instance_id=self.gitlab)
        self.assertEqual(self.job_calls(), [
            ("GET", f"/installation/api/v4/projects/{PROJECT}/jobs/{JOB}", {}),
            ("GET", f"/installation/api/v4/projects/{PROJECT}/jobs/{JOB}/artifacts/{PROMOTION_PATH}", {}),
        ])
        self.assertEqual((result["sha"], result["pipeline_id"], result["status"]), (SHA, 9, "success"))
        self.assertEqual(result["promotion"], {
            "artifact_path": PROMOTION_PATH,
            "artifact_sha256": hashlib.sha256(self.promotion).hexdigest(),
            "repository": REPOSITORY, "release_ref": RELEASE, "digest": DIGEST,
        })
        _, metadata = source_capture("gitlab_promotion_receipt", result)
        self.assertEqual(metadata["source_revision"], SHA)
        self.assertEqual(metadata["source_coordinates"], {
            "artifact_path": PROMOTION_PATH, "artifact_sha256": hashlib.sha256(self.promotion).hexdigest(),
        })

    async def test_promotion_does_not_read_an_artifact_after_a_subject_mismatch(self):
        self.job_mode = "promotion"
        for change in ({"sha": "c" * 40}, {"pipeline_id": 8}, {"ref": "other"}, {"job_name": "another:promote"}):
            with self.subTest(change=change), self.assertRaises(ConnectorError):
                await self.service.connectors.gitlab.call(
                    "gitlab_promotion_receipt", self.promotion_args(**change), instance_id=self.gitlab)
        for mode in ("promotion_failed", "promotion_tag"):
            self.job_mode = mode
            with self.subTest(mode=mode), self.assertRaises(ConnectorError):
                await self.service.connectors.gitlab.call(
                    "gitlab_promotion_receipt", self.promotion_args(), instance_id=self.gitlab)
        self.assertEqual(self.job_calls(), [("GET", f"/installation/api/v4/projects/{PROJECT}/jobs/{JOB}", {})] * 6)

    async def test_promotion_refuses_ambiguous_mismatched_and_oversized_receipts(self):
        self.job_mode = "promotion"
        original = self.promotion
        receipt = json.loads(original)
        for body in (original[:-1] + f', "digest": "{DIGEST}"}}'.encode(),
                     json.dumps(receipt | {"release_ref": REPOSITORY + ":latest"}).encode(),
                     json.dumps(receipt | {"repository": "registry.example.test/other/server"}).encode(),
                     json.dumps(receipt | {"promoted_tags": "1.2.3-rc.9 latest"}).encode(),
                     original + b" " * 16385):
            with self.subTest(bytes=len(body)), self.assertRaises(ConnectorError):
                self.promotion = body
                await self.service.connectors.gitlab.call(
                    "gitlab_promotion_receipt", self.promotion_args(), instance_id=self.gitlab)

    async def test_promotion_does_not_accept_an_arbitrary_artifact_path(self):
        for change in ({"artifact_key": "../server"}, {"artifact_path": ".ci/promotions/server.json"}):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                await self.service.connectors.gitlab.call(
                    "gitlab_promotion_receipt", self.promotion_args(**change), instance_id=self.gitlab)
        self.assertEqual(self.job_calls(), [])

    async def test_invalid_job_records_are_refused_before_the_result(self):
        for mode in ("wrong_job", "wrong_project", "string_project", "missing_pipeline",
                     "bad_status", "bad_sha", "sha_mismatch", "missing_pipeline_sha",
                     "ref_mismatch", "missing_pipeline_ref", "bad_name", "missing_name",
                     "bad_ref", "bad_pipeline_id", "missing_pipeline_id", "other_origin",
                     "credentials", "fragment"):
            with self.subTest(mode=mode):
                self.job_mode = mode
                with self.assertRaisesRegex(ConnectorError, "exact job identity"):
                    await self.service.connectors.gitlab.call(
                        "gitlab_job", {"project_id": str(PROJECT), "job_id": JOB}, instance_id=self.gitlab)

    async def test_link_must_name_this_job_inside_the_installation(self):
        for mode in ("other_job_url", "query", "outside_prefix"):
            with self.subTest(mode=mode):
                self.job_mode = mode
                with self.assertRaisesRegex(ConnectorError, "exact job identity"):
                    await self.service.connectors.gitlab.call(
                        "gitlab_job", {"project_id": str(PROJECT), "job_id": JOB}, instance_id=self.gitlab)
        self.assertEqual(len(self.job_calls()), 3)

    async def test_documented_job_scope_flag_is_not_a_credential(self):
        self.job_mode = "provider_project"
        result = await self.service.connectors.gitlab.call(
            "gitlab_job", {"project_id": str(PROJECT), "job_id": JOB}, instance_id=self.gitlab)
        self.assertEqual(result, {"id": JOB, "project_id": PROJECT, "status": "success",
                                  "name": "pytest", "pipeline_id": 9, "ref": "main",
                                  "sha": SHA, "web_url": LINK})
        self.assertEqual(len(self.job_calls()), 1)

    async def test_allow_failure_is_carried_only_for_a_strict_boolean(self):
        expected = {"id": JOB, "project_id": PROJECT, "status": "success",
                    "name": "pytest", "pipeline_id": 9, "ref": "main",
                    "sha": SHA, "web_url": LINK}
        for mode, value in (("valid", None), ("allow_failure_true", True), ("allow_failure_false", False)):
            with self.subTest(mode=mode):
                self.job_mode = mode
                result = await self.service.connectors.gitlab.call(
                    "gitlab_job", {"project_id": str(PROJECT), "job_id": JOB}, instance_id=self.gitlab)
                self.assertEqual(result, expected if value is None else {**expected, "allow_failure": value})
        for mode in ("allow_failure_string", "allow_failure_number", "allow_failure_null"):
            with self.subTest(mode=mode):
                self.job_mode = mode
                result = await self.service.connectors.gitlab.call(
                    "gitlab_job", {"project_id": str(PROJECT), "job_id": JOB}, instance_id=self.gitlab)
                self.assertEqual(result, expected)
        self.assertEqual(self.job_calls(), [
            ("GET", f"/installation/api/v4/projects/{PROJECT}/jobs/{JOB}", {}),
        ] * 6)
        self.assertFalse(any(call[1].endswith("/trace") for call in self.calls))

    async def test_failure_reason_is_carried_only_for_a_failed_job_with_a_strict_code(self):
        expected = {"id": JOB, "project_id": PROJECT, "status": "success",
                    "name": "pytest", "pipeline_id": 9, "ref": "main",
                    "sha": SHA, "web_url": LINK}
        failed = {**expected, "status": "failed"}
        cases = (
            ({"status": "failed", "failure_reason": "script_failure"},
             {**failed, "failure_reason": "script_failure"}),
            ({"status": "failed", "failure_reason": "a" * 64},
             {**failed, "failure_reason": "a" * 64}),
            ({"status": "failed", "failure_reason": "runner_system_failure"},
             {**failed, "failure_reason": "runner_system_failure"}),
            ({"status": "failed"}, failed),
            ({"status": "failed", "failure_reason": None}, failed),
            ({"status": "failed", "failure_reason": 7}, failed),
            ({"status": "failed", "failure_reason": ""}, failed),
            ({"status": "failed", "failure_reason": "Script_Failure"}, failed),
            ({"status": "failed", "failure_reason": "script-failure"}, failed),
            ({"status": "failed", "failure_reason": "the script failed"}, failed),
            ({"status": "failed", "failure_reason": "script_failure\n"}, failed),
            ({"status": "failed", "failure_reason": "a" * 65}, failed),
            ({"failure_reason": "script_failure"}, expected),
        )
        for overrides, wanted in cases:
            with self.subTest(overrides=overrides):
                self.job_overrides = overrides
                result = await self.service.connectors.gitlab.call(
                    "gitlab_job", {"project_id": str(PROJECT), "job_id": JOB}, instance_id=self.gitlab)
                self.assertEqual(result, wanted)
        self.assertEqual(self.job_calls(), [
            ("GET", f"/installation/api/v4/projects/{PROJECT}/jobs/{JOB}", {}),
        ] * len(cases))
        self.assertFalse(any(call[1].endswith("/trace") for call in self.calls))

    async def test_a_scrubbed_credential_in_the_record_still_refuses_it(self):
        self.job_mode = "credential_in_message"
        with self.assertRaisesRegex(ConnectorError, "exact job identity"):
            await self.service.connectors.gitlab.call(
                "gitlab_job", {"project_id": str(PROJECT), "job_id": JOB}, instance_id=self.gitlab)

    def test_canonical_link_accepts_root_and_prefixed_installations(self):
        from app.integrations.gitlab import job_image

        root = "https://git.example.test/group/project/-/jobs/275157"
        self.assertEqual(
            job_image(self.job_record(root), str(PROJECT), JOB, "https://git.example.test")["web_url"],
            root)
        self.assertEqual(
            job_image(self.job_record(LINK), str(PROJECT), JOB,
                      "https://git.example.test/installation")["web_url"],
            LINK)

    async def test_arbitrary_arguments_never_reach_the_request(self):
        for arguments in ({"project_id": str(PROJECT), "job_id": JOB, "url": "/trace"},
                          {"project_id": str(PROJECT), "job_id": str(JOB)}):
            with self.subTest(arguments=arguments), self.assertRaises(ValidationError):
                await self.service.connectors.gitlab.call("gitlab_job", arguments, instance_id=self.gitlab)
        self.assertEqual(self.job_calls(), [])

    async def test_model_grounds_a_final_answer_in_the_saved_job_source(self):
        objects = ObjectStore(self.database.settings, self.database.security)
        self.assertIsNone(objects.client)
        self.service.source_captures = SourceCaptures(self.database, objects, self.service)
        requests = []

        def driver(messages, info):
            names = {tool.name for tool in info.function_tools}
            requests.append(names)
            returned = [part for message in messages for part in message.parts
                        if isinstance(part, ToolReturnPart)]
            if not returned:
                return ModelResponse(parts=[ToolCallPart(
                    "job", {"project_id": str(PROJECT), "job_id": JOB})])
            value = returned[0].content
            payload = value if isinstance(value, dict) else json.loads(value)
            return ModelResponse(parts=[TextPart(
                f"Job {payload['id']} ({payload['name']}) in pipeline {payload['pipeline_id']} "
                f"on {payload['ref']} is {payload['status']} at {payload['sha']}.")])

        agent = Agent(FunctionModel(driver), deps_type=RunScope,
                      toolsets=[self.service.toolset(self.scope, self.grant)])
        result = await agent.run(
            f"What is the status of GitLab job {JOB} in project {PROJECT}?", deps=self.scope)

        self.assertIn("success", result.output)
        self.assertIn(SHA, result.output)
        self.assertIn("pytest", result.output)
        self.assertIn("pipeline 9 on main", result.output)
        self.assertIn("job", requests[0])
        self.assertNotIn("context_read", requests[0])
        self.assertEqual(self.job_calls(), [
            ("GET", f"/installation/api/v4/projects/{PROJECT}/jobs/{JOB}", {}),
        ])
        async with self.database.sessions() as db:
            rows = list(await db.scalars(select(Artifact)))
        self.assertEqual(len(rows), 1)
        envelope = json.loads(await objects.get(rows[0].digest))
        self.assertEqual(envelope["operation"], "gitlab_job")
        description = envelope["description"]
        self.assertEqual(description["source_revision"], SHA)
        # The HTTP projection keeps only its small coordinate model; the exact
        # observed identities live in observed_scope.
        self.assertEqual(description["source_coordinates"], {})
        self.assertEqual(WorkSourceCoordinates.model_validate(
            description["source_coordinates"]).model_dump(), {
                "unit": "unknown", "start": None, "end": None, "total": None, "has_more": None,
            })
        self.assertEqual(json.loads(json.dumps(description["observed_scope"], ensure_ascii=False)), {
            "project_id": PROJECT, "job_id": JOB, "web_url": LINK,
        })
        self.assertEqual(description["readability"], "readable")
        self.assertEqual(description["source_completeness"], "partial")

    async def test_excluded_job_is_refused_before_dispatch(self):
        self.store.execute(
            "INSERT INTO connection_policies(instance_id,excluded_tools) "
            "VALUES(?, '[\"gitlab_job\"]') "
            "ON CONFLICT(instance_id) DO UPDATE SET excluded_tools=excluded.excluded_tools",
            (self.gitlab,))
        grants = await catalog_grants(self.service, "actor", self.gitlab)
        grant = next(item for item in grants if item.kind == "gitlab")
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            assert turn is not None
            turn.connections = json.dumps([grant.id])
        scope = RunScope("session", "turn", "actor", "test", grants=[grant])
        with self.assertRaisesRegex(PermissionError, "policy does not permit"):
            await self.service.execution.tool(
                scope, grant, "gitlab_job", {"project_id": str(PROJECT), "job_id": JOB},
                ctx=test_gitlab_account_authority.AccountAuthorityTests.call_context(
                    self, scope=scope))
        policy = ConnectionPolicy.model_validate(grant.policy)
        connection = SelectedConnection(grant, policy)
        self.assertIsNone(admitted_catalog_operation(connection, "gitlab_job"))
        self.assertEqual(self.job_calls(), [])

    async def test_normal_catalog_hides_collection_and_keeps_the_job_read(self):
        policy = ConnectionPolicy.model_validate(self.grant.policy)
        connection = SelectedConnection(self.grant, policy)
        self.assertIsNotNone(admitted_catalog_operation(connection, "gitlab_job"))
        self.assertIsNone(admitted_catalog_operation(connection, "gitlab_context_read"))

        definition = build_default_workflow("primary")
        research = definition.node("research")
        graphs = AgentGraphs(SimpleNamespace(
            settings=SimpleNamespace(model_request_limit=100, route_for=lambda _alias: None)))
        operations = {
            state.operation
            for state in graphs._default_connector_states(definition, 1, research, [self.grant])
        }
        self.assertIn("gitlab_job", operations)
        self.assertNotIn("gitlab_context_read", operations)

    async def test_deployment_artifact_returns_verified_job_id_and_exact_bytes(self):
        job_id, content = await self.read_deployment_artifact()
        self.assertEqual((job_id, content), (JOB, ARTIFACT))
        self.assertEqual(self.calls, [
            ("GET", f"/installation/api/v4/projects/{PROJECT}/pipelines/{PIPELINE}", {}),
            ("GET", f"/installation/api/v4/projects/{PROJECT}/pipelines/{PIPELINE}/jobs",
             {"include_retried": "false", "page": "1", "per_page": "100"}),
            ("GET", f"/installation/api/v4/projects/{PROJECT}/jobs/{JOB}/artifacts/{ARTIFACT_PATH}", {}),
        ])

    async def test_deployment_artifact_refuses_job_source_and_sha_mismatches(self):
        cases = [
            ("wrong job name", lambda: None, {"job_name": "other"}),
            ("duplicate job name", lambda: self.deployment_jobs.append(
                {**self.deployment_jobs[0], "id": JOB + 1}), {}),
            ("wrong source", lambda: self.deployment_pipeline.update(source="web"), {}),
            ("wrong pipeline sha", lambda: self.deployment_pipeline.update(sha="b" * 40), {}),
            ("wrong pipeline ref", lambda: self.deployment_pipeline.update(ref="other"), {}),
            ("wrong project", lambda: self.deployment_pipeline.update(project_id=PROJECT + 1), {}),
            ("wrong job pipeline", lambda: self.deployment_jobs[0]["pipeline"].update(id=PIPELINE + 1), {}),
            ("wrong job commit", lambda: self.deployment_jobs[0]["commit"].update(id="b" * 40), {}),
            ("wrong job ref", lambda: self.deployment_jobs[0].update(ref="other"), {}),
            ("failed job", lambda: self.deployment_jobs[0].update(status="failed"), {}),
            ("tagged job", lambda: self.deployment_jobs[0].update(tag=True), {}),
            ("missing tag", lambda: self.deployment_jobs[0].pop("tag"), {}),
            ("retried job", lambda: self.deployment_jobs[0].update(retried=True), {}),
            ("malformed retried", lambda: self.deployment_jobs[0].update(retried="no"), {}),
            ("malformed job id", lambda: self.deployment_jobs[0].update(id=True), {}),
            ("missing job pipeline", lambda: self.deployment_jobs[0].pop("pipeline"), {}),
            ("missing job commit", lambda: self.deployment_jobs[0].pop("commit"), {}),
        ]
        for name, mutate, overrides in cases:
            with self.subTest(case=name):
                self.reset_deployment()
                mutate()
                with self.assertRaises(ConnectorError):
                    await self.read_deployment_artifact(**overrides)
                self.assertEqual(self.artifact_calls(), [])

    async def test_deployment_artifact_refuses_missing_or_partial_inventory(self):
        for name, prepare in [
            ("paginated pipeline", lambda: self.deployment_pipeline_headers.update({"x-next-page": "2"})),
            ("missing jobs pagination coverage", lambda: setattr(self, "deployment_jobs_headers", {})),
            ("empty nonterminal jobs page", lambda: (
                self.deployment_jobs_headers.update({"x-next-page": "2"}),
                setattr(self, "deployment_second_page", []),
                setattr(self, "deployment_second_page_headers", {"x-next-page": "3"}))),
            ("duplicate job across pages", lambda: (
                self.deployment_jobs_headers.update({"x-next-page": "2"}),
                setattr(self, "deployment_second_page", [self.deployment_jobs[0]]))),
            ("paginated artifact", lambda: setattr(
                self, "deployment_artifact_response",
                httpx.Response(200, content=ARTIFACT, headers={"x-next-page": "2"}))),
        ]:
            with self.subTest(case=name):
                self.reset_deployment()
                prepare()
                with self.assertRaises(ConnectorError):
                    await self.read_deployment_artifact()

    async def test_deployment_artifact_refuses_partial_oversized_and_empty_bytes(self):
        self.reset_deployment()
        self.deployment_artifact_status = 206
        self.deployment_artifact = b"part"
        with self.assertRaises(ConnectorError):
            await self.read_deployment_artifact()
        self.reset_deployment()
        self.deployment_artifact = b"abc"
        self.deployment_artifact_headers = {"content-length": "10"}
        with self.assertRaises(ConnectorError):
            await self.read_deployment_artifact()
        self.reset_deployment()
        self.deployment_artifact = b""
        with self.assertRaises(ConnectorError):
            await self.read_deployment_artifact()
        self.reset_deployment()
        self.deployment_artifact_status = 404
        self.deployment_artifact = b"missing"
        with self.assertRaises(ConnectorError):
            await self.read_deployment_artifact()
        self.reset_deployment()
        self.deployment_artifact = b"x" * (1024 * 1024 + 1)
        with self.assertRaises(ConnectorError):
            await self.read_deployment_artifact()
        self.reset_deployment()
        self.deployment_artifact = b"x" * (1024 * 1024)
        self.assertEqual(await self.read_deployment_artifact(), (JOB, self.deployment_artifact))

    async def test_deployment_artifact_refuses_malformed_identities_and_paths_before_network(self):
        async def deny():
            raise PermissionError("network must not be reached")

        cases = [
            {"project_id": "0"}, {"project_id": "02"}, {"project_id": "abc"},
            {"project_id": "2/3"}, {"project_id": 2}, {"project_id": None},
            {"pipeline_id": 0}, {"pipeline_id": -1}, {"pipeline_id": True},
            {"pipeline_id": "9"}, {"pipeline_id": None},
            {"sha": "A" * 40}, {"sha": "a" * 39}, {"sha": None},
            {"ref": ""}, {"ref": " main"}, {"ref": "main\n"}, {"ref": None},
            {"job_name": ""}, {"job_name": " "}, {"job_name": "pytest\n"},
            {"job_name": " leading"}, {"job_name": "trailing "}, {"job_name": "x" * 513},
            {"job_name": None},
            {"artifact_path": ""}, {"artifact_path": "."}, {"artifact_path": ".."},
            {"artifact_path": "../out"}, {"artifact_path": "/out"}, {"artifact_path": "a//b"},
            {"artifact_path": "a\\b"}, {"artifact_path": "a/./b"}, {"artifact_path": "a%2fb"},
            {"artifact_path": "a?b"}, {"artifact_path": "a#b"}, {"artifact_path": "a\x00b"},
            {"artifact_path": "x" * 4097}, {"artifact_path": None},
        ]
        for overrides in cases:
            with self.subTest(overrides=overrides):
                calls = len(self.calls)
                with self.assertRaises(ConnectorError):
                    await self.read_deployment_artifact(authorize=deny, **overrides)
                self.assertEqual(len(self.calls), calls)

    async def test_deployment_artifact_authorizes_before_network_access(self):
        checks = []

        async def deny():
            checks.append("denied")
            raise PermissionError("revoked")

        with self.assertRaises(PermissionError):
            await self.read_deployment_artifact(authorize=deny)
        self.assertEqual(checks, ["denied"])
        self.assertEqual(self.calls, [])

        self.reset_deployment()
        checks.clear()

        async def revoke_before_artifact():
            checks.append("check")
            if len(checks) > 4:
                raise PermissionError("revoked")

        with self.assertRaises(PermissionError):
            await self.read_deployment_artifact(authorize=revoke_before_artifact)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.artifact_calls(), [])

    def test_deterministic_context_collection_keeps_its_authority_footprint(self):
        node = DeterministicNode(
            id="fetch", label="Fetch", operation="gitlab_context_read",
            grant_id=self.grant.id, outputs=("observations",), outcomes=("success",))
        definition = AgentGraphDefinition(
            id="context-graph", name="Context graph", entry_node_id="fetch", nodes=(node,),
            edges=(AgentEdge(id="end", source_node_id="fetch", on_outcome="success",
                             target_node_id=None),))
        _models, tools = AgentGraphs._manifest_footprint(definition)
        self.assertIn("gitlab_context_read", tools)


if __name__ == "__main__":
    unittest.main()
