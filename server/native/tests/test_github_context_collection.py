"""Finite GitHub read primitives at the synthetic HTTP boundary."""

import asyncio
import base64
import copy
import json
import types
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from app.connector_errors import ConnectorError
from app.context_budget import SourceContextBudget, SourceContextBudgetExceeded
from app.context_contracts import ContextLimits
from app.github import CIChecks, GitHub, ReadPullRequest, github_source_budgets
from app.github_coding import File, Ref


class GitHubReadPrimitiveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.github = object.__new__(GitHub)
        self.github.api_url = "https://api.github.test"
        self.github.repository_name = lambda _: "owner/repo"
        self.requests = []
        self.responses = []
        original = httpx.AsyncClient

        def respond(request):
            self.requests.append((request.method, request.url.path, dict(request.url.params)))
            return httpx.Response(200, json=self.responses.pop(0))

        transport = httpx.MockTransport(respond)
        self.client = patch("app.github.httpx.AsyncClient", side_effect=lambda **kw: original(
            transport=transport, trust_env=False, **kw,
        ))
        self.client.start()
        self.addCleanup(self.client.stop)

    def test_preflight_binds_repository_and_rejects_mixed_facets_before_lookup(self):
        from app.context_contracts import ContextRequirements

        limits = {"requests": 10, "pages": 3, "items": 20, "bytes": 10000, "seconds": 10}
        facet = {"name": "file", "required": True, "max_age_seconds": 30, "refresh": "input",
                 "limits": limits, "operation": "github_file",
                 "arguments": {"repository_id": 12, "path": "x", "ref": "a" * 40}}
        requirements = ContextRequirements.model_validate({"facets": [facet], "limits": limits, "native_input_bytes": 10000})
        self.github.target = lambda value: value
        operations = self.github.context_operations(requirements, repository_id=12)
        self.assertEqual([item[0] for item in operations], ["github_repository", "github_file", "github_commit"])
        self.assertEqual(operations[1][1]["ref"], "a" * 40)
        self.assertEqual(self.requests, [])
        mixed = ContextRequirements.model_validate({"facets": [facet, {**facet, "name": "other",
            "operation": "gitlab_project", "arguments": {"project_id": "5"}}],
            "limits": limits, "native_input_bytes": 10000})
        self.github.target = lambda _: self.fail("mixed request reached target lookup")
        with self.assertRaises(ValueError):
            self.github.context_operations(mixed, repository_id=12)

    async def test_file_and_history_use_explicit_sha_and_page_size(self):
        sha = "a" * 40
        self.responses = [{"type": "file", "encoding": "base64", "content": "aGk=", "sha": "b" * 40},
                          [{"sha": sha}, {"sha": "c" * 40}]]
        check = AsyncMock()
        file = await self.github.coding_read_target("github_file", File(path="a.txt", ref=sha), 12, "token", check)
        history = await self.github.coding_read_target("github_commits", Ref(ref=sha), 12, "token", check, page_size=2)
        self.assertEqual(file["data"]["sha"], "b" * 40)
        self.assertEqual(self.requests[0][2]["ref"], sha)
        self.assertEqual(self.requests[1][2], {"per_page": "2", "page": "1", "sha": sha})
        self.assertEqual(history["next_page"], 2)

    async def test_denied_constituent_never_calls_provider(self):
        check = AsyncMock(side_effect=PermissionError("denied"))
        with self.assertRaises(PermissionError):
            await self.github.coding_read_target("github_file", File(path="a", ref="a" * 40), 12, "token", check)
        self.assertEqual(self.requests, [])

    async def test_pr_brackets_revisions_and_marks_missing_patch(self):
        pr = {"number": 7, "changed_files": 2, "base": {"repo": {"id": 12}, "sha": "b" * 40, "ref": "main"},
              "head": {"sha": "a" * 40, "ref": "feature"}}
        self.responses = [pr, [{"filename": "binary"}], copy.deepcopy(pr)]
        result = await self.github.read_pull_request_target(ReadPullRequest(number=7), 12, "token", AsyncMock(), page_size=1)
        self.assertEqual(result["files"][0]["patch_coverage"], "unavailable_from_provider")
        self.assertEqual((result["head"], result["base_sha"], result["next_page"]), ("a" * 40, "b" * 40, 2))
        self.assertEqual(self.requests[1][2]["per_page"], "1")
        changed = copy.deepcopy(pr)
        changed["head"]["sha"] = "c" * 40
        self.responses = [pr, [], changed]
        with self.assertRaisesRegex(ConnectorError, "changed while reading"):
            await self.github.read_pull_request_target(ReadPullRequest(number=7), 12, "token", AsyncMock())

    async def test_ci_checks_use_bounded_page_and_authority(self):
        self.responses = [{"check_runs": [{"id": 1}]}, [{"id": 2}]]
        check = AsyncMock()
        result = await self.github.read_ci_target("github_ci_checks", CIChecks(head_sha="a" * 40), 12, "token", check, page_size=1)
        self.assertEqual(result["next_page"], 2)
        self.assertEqual(len(self.requests), 2)
        self.assertTrue(all(request[2]["per_page"] == "1" for request in self.requests))
        self.assertGreaterEqual(check.await_count, 5)

    async def test_file_redacts_token_in_keys_and_decoded_content(self):
        secret = "secret-token"
        content = base64.b64encode(f"before {secret} after".encode()).decode()
        self.responses = [{"encoding": "base64", "content": content, "type": "file",
                           f"key-{secret}": {"nested": secret}}]
        result = await self.github.coding_read_target("github_file", File(path="a", ref="a" * 40), 12,
                                                      secret, AsyncMock())
        self.assertNotIn(secret, str(result))
        self.assertNotIn(secret.encode(), base64.b64decode(result["data"]["content"]))

    async def test_existing_coding_and_ci_entrypoints_share_read_implementations(self):
        self.github.installation_token = AsyncMock(return_value="token")
        self.github.coding_authority = lambda *_: None
        self.github.ensure_ci_allowed = lambda *_: None
        self.github.selected_target = AsyncMock(return_value=12)
        sha = "a" * 40
        self.responses = [{"type": "file", "encoding": "base64", "content": "aGk="},
                          {"check_runs": []}, []]
        result = await self.github.coding_read({}, "github_file", File(path="a", ref=sha), 1, 12)
        checks = await self.github.read_ci({"github_connection_version": 1}, "github_ci_checks", CIChecks(head_sha=sha))
        self.assertEqual(result["data"]["content"], "aGk=")
        self.assertEqual(checks["head_sha"], sha)
        self.assertEqual(self.github.installation_token.await_count, 2)


class GitHubBudgetTransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.github = object.__new__(GitHub)
        # Token minting is fenced to the exact bound instance and generation.
        self.github.instance_id = "9f3c5d64-6f0e-4c8b-9a1e-2f7f4b6c8d10"
        self.github.enrollment_generation = 1
        self.github.connectors = types.SimpleNamespace(
            instance=lambda instance_id: {"instance_id": instance_id, "provider": "github", "generation": 1},
            connection_revision=lambda instance_id: 1,
        )
        self.github.api_url = "https://api.github.test"
        self.calls = []
        self.replies = []
        original = httpx.AsyncClient

        class Chunks(httpx.AsyncByteStream):
            def __init__(self, chunks):
                self.chunks = chunks

            async def __aiter__(self):
                for chunk in self.chunks:
                    yield chunk

        def respond(request):
            self.calls.append((request.method, request.url.path))
            status, headers, chunks = self.replies.pop(0)
            return httpx.Response(status, headers=headers, stream=Chunks(chunks))

        transport = httpx.MockTransport(respond)
        client = patch("app.github.httpx.AsyncClient", side_effect=lambda **kw: original(
            transport=transport, trust_env=False, **kw,
        ))
        client.start()
        self.addCleanup(client.stop)

    @staticmethod
    def budget(*, requests=5, bytes=1000, seconds=10, clock=None):
        limits = ContextLimits(requests=requests, pages=5, items=5, bytes=bytes, seconds=seconds)
        return SourceContextBudget(limits, **({"clock": clock} if clock else {}))

    async def test_request_cap_and_second_budget_preflight_do_not_dispatch(self):
        overall, facet = self.budget(), self.budget(requests=1)
        self.replies = [(200, {}, [b'{}'])]
        with github_source_budgets(overall, facet):
            self.assertEqual(await self.github.request("GET", "/one"), {})
            with self.assertRaises(SourceContextBudgetExceeded) as error:
                await self.github.request("GET", "/two")
        self.assertEqual(error.exception.reason, "limit_requests")
        self.assertEqual((len(self.calls), overall.usage()["requests"], facet.usage()["requests"]), (1, 1, 1))

    async def test_second_budget_commit_expiry_rolls_back_first_reservation(self):
        overall, facet = self.budget(), self.budget()
        with (github_source_budgets(overall, facet),
              patch.object(facet, "before_request", side_effect=SourceContextBudgetExceeded("limit_time")),
              self.assertRaises(SourceContextBudgetExceeded) as error):
            await self.github.request("GET", "/one")
        self.assertEqual(error.exception.reason, "limit_time")
        self.assertEqual((self.calls, overall.usage()["requests"], facet.usage()["requests"]), ([], 0, 0))

    async def test_chunk_limit_stops_before_retaining_next_chunk(self):
        overall, facet = self.budget(), self.budget(bytes=4)
        self.replies = [(200, {}, [b'1234', b'5678'])]
        with github_source_budgets(overall, facet), self.assertRaises(SourceContextBudgetExceeded) as error:
            await self.github.request("GET", "/data")
        self.assertEqual(error.exception.reason, "limit_bytes")
        self.assertEqual((overall.usage()["wire_bytes"], facet.usage()["wire_bytes"]), (8, 8))
        self.assertEqual(len(self.calls), 1)

    async def test_expired_deadline_denies_before_http(self):
        now = [0.0]
        budget = self.budget(seconds=1, clock=lambda: now[0])
        now[0] = 1.0
        with github_source_budgets(budget), self.assertRaises(SourceContextBudgetExceeded) as error:
            await self.github.request("GET", "/data")
        self.assertEqual(error.exception.reason, "limit_time")
        self.assertEqual((self.calls, budget.usage()["requests"]), ([], 0))

    async def test_allowed_redirect_is_two_attempts_and_obeys_cap(self):
        self.replies = [(302, {"location": "https://api.github.test/repositories/12"}, [b'']),
                        (200, {}, [b'{"id":12}'])]
        budget = self.budget(requests=2)
        with github_source_budgets(budget):
            self.assertEqual(await self.github.request("GET", "/repos/owner/name", repository_redirect=True), {"id": 12})
        self.assertEqual((len(self.calls), budget.usage()["requests"]), (2, 2))
        self.replies = [(302, {"location": "https://api.github.test/repositories/12"}, [b''])]
        budget = self.budget(requests=1)
        with github_source_budgets(budget), self.assertRaises(SourceContextBudgetExceeded) as error:
            await self.github.request("GET", "/repos/owner/name", repository_redirect=True)
        self.assertEqual(error.exception.reason, "limit_requests")
        self.assertEqual((len(self.calls), budget.usage()["requests"]), (3, 1))

    async def test_installation_token_mint_uses_same_budget(self):
        self.github.tokens = {}
        self.github.token_lock = asyncio.Lock()
        self.github.target = lambda repository, credentials: repository
        self.github.connected_ids = lambda _: [12]
        self.github.app_config = lambda: {"id": 1}
        self.github.app_jwt = lambda _: "synthetic-app-token"
        credentials = {"installation_id": 99}
        self.replies = [(201, {}, [b'{"token":"synthetic-token","expires_at":"2099-01-01T00:00:00Z"}'])]
        budget = self.budget(requests=1)
        with github_source_budgets(budget):
            value = await self.github.installation_token(credentials, repository=12)
            with self.assertRaises(SourceContextBudgetExceeded):
                await self.github.request("GET", "/repositories/12", token=value)
        self.assertEqual(self.calls, [("POST", "/app/installations/99/access_tokens")])
        self.assertEqual(budget.usage()["requests"], 1)


class GitHubCollectorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        GitHubReadPrimitiveTests.setUp(self)
        self.client.stop()
        original = httpx.AsyncClient

        class JsonStream(httpx.AsyncByteStream):
            def __init__(self, value):
                self.value = value

            async def __aiter__(self):
                yield json.dumps(self.value).encode()

        def respond(request):
            self.requests.append((request.method, request.url.path, dict(request.url.params)))
            return httpx.Response(200, stream=JsonStream(self.responses.pop(0)))

        client = patch("app.github.httpx.AsyncClient", side_effect=lambda **kw: original(
            transport=httpx.MockTransport(respond), trust_env=False, **kw,
        ))
        client.start()
        self.addCleanup(client.stop)
        self.github.target = lambda value: value
        self.github.installation_token = AsyncMock(return_value="synthetic-token")
        self.limits = {"requests": 30, "pages": 10, "items": 10, "bytes": 100000, "seconds": 10}

    def requirements(self, facets, *, limits=None):
        from app.context_contracts import ContextRequirements

        policy = {"required": True, "max_age_seconds": 60, "refresh": "input", "limits": self.limits}
        return ContextRequirements.model_validate({"facets": [{**policy, **facet} for facet in facets],
                                                   "limits": limits or self.limits, "native_input_bytes": 10000})

    async def test_file_history_and_pr_collect_real_identity_and_revisions(self):
        from app.capabilities import descriptor_for
        from app.github import source_capture

        sha, base = "a" * 40, "b" * 40
        repo = {"id": 12, "full_name": "owner/repo", "default_branch": "main"}
        pr = {"number": 7, "changed_files": 1, "base": {"repo": {"id": 12}, "sha": base, "ref": "main"},
              "head": {"sha": sha, "ref": "feature"}}
        self.responses = [repo, {"sha": sha}, {"type": "file", "encoding": "base64", "content": "aGk=", "sha": "c" * 40},
                          repo, [{"sha": sha}], [{"sha": sha}], repo, pr, [{"filename": "x", "patch": "diff"}], copy.deepcopy(pr)]
        requirements = self.requirements([
            {"name": "file", "operation": "github_file", "arguments": {"repository_id": 12, "path": "x", "ref": sha}},
            {"name": "history", "operation": "github_commits", "arguments": {"repository_id": 12, "ref": "main"}},
            {"name": "pr", "operation": "github_pull_request", "arguments": {"repository_id": 12, "number": 7}},
        ])
        authorize = AsyncMock(return_value=True)
        result = await self.github.collect_context(requirements, repository_id=12, authorize_read=authorize)
        self.assertEqual(len(result.observations), 3)
        self.assertEqual(result.usage.requests, 10)
        self.assertEqual(result.observations[0].revisions[0].value, sha)
        self.assertEqual(result.observations[1].revisions[0].value, sha)
        self.assertEqual([r.value for r in result.observations[2].revisions], [sha, base])
        self.assertEqual(result.observations[0].body["data"]["sha"], "c" * 40)
        self.assertIsNone(result.revision)
        self.assertTrue(any(call.args[1].get("ref") == sha for call in authorize.await_args_list))
        projected, metadata = source_capture("github_context_read", result.model_dump(mode="json"))
        self.assertEqual(projected["observations"][2]["revisions"][0]["value"], sha)
        self.assertIsNone(metadata["source_revision"])
        for operation in ("github_repository", "github_file", "github_commits", "github_commit", "github_pull_request"):
            self.assertFalse(descriptor_for(operation).remote_inference)

    async def test_request_cap_returns_gap_without_dispatching_next_request(self):
        repo = {"id": 12, "full_name": "owner/repo", "default_branch": "main"}
        self.responses = [repo]
        limits = {**self.limits, "requests": 1}
        requirements = self.requirements([{"name": "file", "operation": "github_file",
                                          "arguments": {"repository_id": 12, "path": "x", "ref": "a" * 40}}], limits=limits)
        result = await self.github.collect_context(requirements, repository_id=12, authorize_read=AsyncMock(return_value=True))
        self.assertEqual(result.observations[0].gaps[0].reason, "limit_requests")
        self.assertIsNone(result.observations[0].body)
        self.assertEqual(len(self.requests), 1)
        denied = await self.github.collect_context(requirements, repository_id=12, authorize_read=AsyncMock(return_value=False))
        self.assertEqual(denied.observations[0].gaps[0].reason, "not_authorized")
        self.assertIsNone(denied.observations[0].body)
        self.assertEqual(len(self.requests), 1)
        workflow = self.requirements([{"name": "branches", "operation": "github_branches",
                                      "arguments": {"repository_id": 12}}])
        unsupported = await self.github.collect_context(workflow, repository_id=12, authorize_read=AsyncMock(return_value=True))
        self.assertEqual(unsupported.observations[0].gaps[0].reason, "unsupported")
        self.assertIsNone(unsupported.observations[0].body)
        self.assertEqual(len(self.requests), 1)

    async def test_missing_patch_and_pr_drift_are_not_complete(self):
        sha, base = "a" * 40, "b" * 40
        repo = {"id": 12, "full_name": "owner/repo"}
        pr = {"number": 7, "changed_files": 1, "base": {"repo": {"id": 12}, "sha": base, "ref": "main"},
              "head": {"sha": sha, "ref": "feature"}}
        requirements = self.requirements([{"name": "pr", "operation": "github_pull_request",
                                           "arguments": {"repository_id": 12, "number": 7}}])
        self.responses = [repo, pr, [{"filename": "binary"}], copy.deepcopy(pr)]
        result = await self.github.collect_context(requirements, repository_id=12, authorize_read=AsyncMock(return_value=True))
        self.assertEqual(result.observations[0].coverage.state, "partial")
        self.assertEqual(result.observations[0].gaps[0].reason, "unknown_coverage")
        changed = copy.deepcopy(pr)
        changed["head"]["sha"] = "c" * 40
        self.responses = [repo, pr, [], changed]
        result = await self.github.collect_context(requirements, repository_id=12, authorize_read=AsyncMock(return_value=True))
        self.assertEqual(result.observations[0].gaps[0].reason, "source_changed")
        self.assertIsNone(result.observations[0].body)


    async def test_oversized_wire_stops_next_facet_and_records_delivery(self):
        repo = {"id": 12, "full_name": "owner/repo", "default_branch": "main"}
        self.responses = [repo]
        limits = {**self.limits, "bytes": 10}
        facets = [{"name": name, "operation": "github_file",
                   "arguments": {"repository_id": 12, "path": name, "ref": "a" * 40}}
                  for name in ("first", "second")]
        result = await self.github.collect_context(self.requirements(facets, limits=limits), repository_id=12,
                                                   authorize_read=AsyncMock(return_value=True))
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(result.usage.wire_bytes, len(json.dumps(repo).encode()))
        self.assertEqual(result.observations[0].usage.wire_bytes, result.usage.wire_bytes)
        self.assertEqual([item.gaps[0].reason for item in result.observations], ["limit_bytes", "limit_bytes"])
        self.assertTrue(all(item.body is None for item in result.observations))


class GitHubCICollectorTests(unittest.IsolatedAsyncioTestCase):
    setUp = GitHubCollectorTests.setUp
    requirements = GitHubCollectorTests.requirements

    def run_row(self, *, attempt=2, sha="a" * 40, updated="2026-01-01T00:00:00Z"):
        return {"id": 44, "run_attempt": attempt, "head_sha": sha, "repository": {"id": 12},
                "updated_at": updated, "status": "completed", "conclusion": "success"}

    def jobs_request(self):
        return self.requirements([{"name": "jobs", "operation": "github_workflow_jobs",
            "arguments": {"repository_id": 12, "run_id": 44, "run_attempt": 2, "head_sha": "a" * 40}}])

    async def test_exact_attempt_job_endpoint_and_observed_identities(self):
        repo = {"id": 12, "full_name": "owner/repo"}
        run = self.run_row()
        job = {"id": 51, "run_id": 44, "run_attempt": 2, "head_sha": "a" * 40, "steps": []}
        self.responses = [repo, run, {"total_count": 1, "jobs": [job]}, copy.deepcopy(run)]
        authorize = AsyncMock(return_value=True)
        result = await self.github.collect_context(self.jobs_request(), repository_id=12, authorize_read=authorize)
        observation = result.observations[0]
        self.assertEqual(observation.coverage.state, "complete")
        self.assertEqual(observation.body['run']['run_attempt'], 2)
        self.assertEqual([item.id for item in observation.observed], ["12", "44", "51"])
        self.assertIn(("GET", "/repositories/12/actions/runs/44/attempts/2/jobs"),
                      [(method, path) for method, path, _ in self.requests])
        self.assertTrue(any(call.args[0] == 'github_workflow_runs' and call.args[1]['run_attempt'] == 2
                            for call in authorize.await_args_list))
        self.responses = [repo, run, {"total_count": 1, "jobs": [job]}, copy.deepcopy(run)]
        implicit = self.requirements([{"name": "jobs", "operation": "github_workflow_jobs",
            "arguments": {"repository_id": 12, "run_id": 44}}])
        authorize = AsyncMock(return_value=True)
        result = await self.github.collect_context(implicit, repository_id=12, authorize_read=authorize)
        self.assertEqual(result.observations[0].body['run']['run_attempt'], 2)
        self.assertTrue(any(call.args[0] == 'github_workflow_jobs' and call.args[1]['run_attempt'] == 2
                            and call.args[1]['head_sha'] == 'a' * 40 for call in authorize.await_args_list))

    async def test_attempt_and_sha_drift_refuse_and_missing_association_is_partial(self):
        repo, run = {"id": 12, "full_name": "owner/repo"}, self.run_row()
        job = {"id": 51, "run_id": 44, "run_attempt": 2, "head_sha": "a" * 40, "steps": []}
        for changed in (self.run_row(attempt=3), self.run_row(sha="b" * 40)):
            self.responses = [repo, run, {"total_count": 1, "jobs": [job]}, changed]
            result = await self.github.collect_context(self.jobs_request(), repository_id=12, authorize_read=AsyncMock(return_value=True))
            self.assertEqual(result.observations[0].gaps[0].reason, "source_changed")
            self.assertIsNone(result.observations[0].body)
        self.responses = [repo, run, {"total_count": 1, "jobs": [{"id": 51, "steps": []}]}, copy.deepcopy(run)]
        result = await self.github.collect_context(self.jobs_request(), repository_id=12, authorize_read=AsyncMock(return_value=True))
        self.assertEqual(result.observations[0].coverage.state, "partial")
        self.assertEqual(result.observations[0].gaps[0].reason, "unknown_coverage")

    async def test_check_cap_and_missing_association_are_explicit(self):
        sha = "a" * 40
        requirements = self.requirements([{"name": "ci", "operation": "github_ci_checks",
                                            "arguments": {"repository_id": 12, "head_sha": sha}}])
        self.responses = [{"id": 12, "full_name": "owner/repo"}, {"sha": sha},
                          {"total_count": 1001, "check_runs": [{"id": 7}]}, [{"id": 8, "state": "success"}]]
        result = await self.github.collect_context(requirements, repository_id=12, authorize_read=AsyncMock(return_value=True))
        self.assertEqual(result.observations[0].coverage.state, "partial")
        self.assertTrue(any(gap.reason == "unknown_coverage" for gap in result.observations[0].gaps))
        self.assertEqual(result.observations[0].revisions[0].value, sha)
        requirements = self.requirements([{"name": "runs", "operation": "github_workflow_runs",
                                            "arguments": {"repository_id": 12, "branch": "main"}}])
        self.responses = [{"id": 12, "full_name": "owner/repo"},
                          {"total_count": 1, "workflow_runs": [self.run_row()]}]
        result = await self.github.collect_context(requirements, repository_id=12, authorize_read=AsyncMock(return_value=True))
        self.assertEqual(result.observations[0].coverage.state, "partial")
        self.assertTrue(any(gap.reason == "unknown_coverage" for gap in result.observations[0].gaps))
