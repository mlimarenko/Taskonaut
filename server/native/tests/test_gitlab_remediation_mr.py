"""Generated remediation branches require the exact default head and their commit."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import unquote

import httpx
from app.connector_errors import ConnectorError
from app.integrations.gitlab import (
    Create,
    CreateCommit,
    GitLab,
    RemediationAdmit,
    Update,
    mr_fingerprint,
    mr_image,
)
from app.integrations.remediation import (
    destination_identity,
    finding_identity,
    remediation_target,
    validate_current_default_trivy_packet,
)
from pydantic import ValidationError

from taskonaut.contracts import Grant, RunScope
from taskonaut.goal_contracts import EngineeringGoalTerms, GoalContractSnapshot
from taskonaut.goals import Goals

BASE = "a" * 40
COMMIT = "b" * 40
NEXT = "c" * 40
INSTANCE = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
PROJECT = "7"
BRANCH = "taskonaut/remediation-" + "d" * 64
PACKET = {
    "provider": "gitlab",
    "project_id": "68",
    "qualification": "current_default",
    "project": {"id": 68, "path_with_namespace": "piping-space/products/taskonaut"},
    "default_branch": {"name": "develop", "sha_before": BASE, "sha_after": BASE},
    "pipeline": {"id": 71, "sha": BASE, "ref": "develop", "status": "success"},
    "source_revision": BASE,
    "job": {"id": 88, "name": "trivy:image", "status": "failed", "tag": False, "ref": "develop"},
    "target": {
        "name": "taskonaut-server",
        "digest": "sha256:" + "1" * 64,
        "deployed_digest": None,
        "applicability": "unknown",
        "applicability_reason": "no_deployed_digest",
        "artifact_path": ".ci/reports/trivy/images/images/taskonaut-server/image.json",
        "artifact_sha256": "f" * 64,
        "artifact_url": "https://git.example.test/artifact",
        "artifact_size": 123,
    },
    "scanner": {"name": "trivy", "version": "0.50", "server_version": None, "created_at": None},
    "database": {"status": "fresh", "updated_at": "2026-12-03T00:00:00Z",
                 "next_update": None, "max_age_hours": 48},
    "outcome": "findings",
    "reason": None,
    "summary": {"findings": 1, "applicable": 0, "unknown_applicability": 1, "duplicates_removed": 0,
                "unique_advisories": 1, "unique_cves": 1},
    "findings": [{
        "key": "old-source-revision-key",
        "advisory_id": "CVE-2026-0001",
        "advisory_ids": ["CVE-2026-0001"],
        "package": "openssl",
        "installed_version": "3.0.1",
        "fixed_versions": ["3.0.2"],
        "minimal_fix": None,
        "minimal_fix_reason": None,
        "severity": "HIGH",
        "title": None,
        "category": "os_package",
        "surface": "debian 12",
        "applicability": "unknown",
        "applicability_reason": "no_deployed_digest",
        "primary_link": None,
    }],
}


async def adapter_call(adapter, name, arguments):
    return await adapter.call(name, arguments, instance_id=INSTANCE)


def mr_args(source_branch=BRANCH, target_branch="main"):
    return {
        "project_id": PROJECT,
        "source_branch": source_branch,
        "target_branch": target_branch,
        "title": "Fix finding",
        "description": "Finding evidence",
    }


class Fixture:
    """Stateful local GitLab HTTP fixture for one project."""

    def __init__(self, *, default_sha=BASE, served_project_id=None):
        self.served_project_id = served_project_id or PROJECT
        self.branches = {"main": default_sha, BRANCH: COMMIT}
        self.commits = {COMMIT: {"id": COMMIT, "parent_ids": [BASE], "message": "Fix finding"}}
        self.merge_requests = []
        self.mr_bodies = []
        self.calls = []

    @property
    def post_mrs(self):
        return len(self.mr_bodies)

    def respond(self, request):
        path = request.url.path.removeprefix("/api/v4")
        method = request.method
        self.calls.append((method, path))
        if method == "GET" and path == f"/projects/{PROJECT}":
            return httpx.Response(200, json={"id": int(self.served_project_id), "default_branch": "main"})
        if method == "GET" and path.startswith(f"/projects/{PROJECT}/repository/branches/"):
            name = unquote(path.rsplit("/repository/branches/", 1)[1])
            head = self.branches.get(name)
            if head is None:
                return httpx.Response(404)
            return httpx.Response(200, json={"name": name, "protected": name == "main",
                                             "commit": {"id": head}})
        if method == "GET" and path.startswith(f"/projects/{PROJECT}/repository/commits/"):
            sha = path.rsplit("/", 1)[1]
            if sha == BASE:
                return httpx.Response(200, json={"id": BASE})
            row = self.commits.get(sha)
            return httpx.Response(200, json=row) if row is not None else httpx.Response(404)
        if method == "GET" and path == f"/projects/{PROJECT}/merge_requests":
            source = request.url.params.get("source_branch")
            return httpx.Response(200, json=[
                mr for mr in self.merge_requests if mr["source_branch"] == source
            ])
        if method == "GET" and path.startswith(f"/projects/{PROJECT}/merge_requests/"):
            iid = int(path.rsplit("/", 1)[1])
            row = next((mr for mr in self.merge_requests if mr["iid"] == iid), None)
            return httpx.Response(200, json=row) if row is not None else httpx.Response(404)
        if method == "POST" and path == f"/projects/{PROJECT}/merge_requests":
            body = json.loads(request.content)
            self.mr_bodies.append(body)
            assignees = [{"id": uid} for uid in body.get("assignee_ids", [])]
            reviewers = [{"id": uid} for uid in body.get("reviewer_ids", [])]
            labels = [s for s in body["labels"].split(",") if s] if isinstance(body.get("labels"), str) else list(body.get("labels") or [])
            mr = {"id": 1000, "iid": 1, "project_id": int(PROJECT), "title": body["title"],
                  "description": body.get("description", ""), "updated_at": "2026-12-03T00:00:00Z",
                  "source_branch": body["source_branch"], "target_branch": body["target_branch"],
                  "state": "opened", "source_project_id": int(PROJECT), "target_project_id": int(PROJECT),
                  "sha": self.branches.get(body["source_branch"]),
                  "assignees": assignees, "reviewers": reviewers, "labels": labels}
            self.merge_requests.append(mr)
            return httpx.Response(201, json=mr)
        if method == "PUT" and path.startswith(f"/projects/{PROJECT}/merge_requests/"):
            iid = int(path.rsplit("/", 1)[1])
            body = json.loads(request.content)
            self.mr_bodies.append(body)
            mr = next((row for row in self.merge_requests if row["iid"] == iid), None)
            if mr is None:
                return httpx.Response(404)
            if "title" in body:
                mr["title"] = body["title"]
            if "description" in body:
                mr["description"] = body["description"]
            if "assignee_ids" in body:
                mr["assignees"] = [{"id": uid} for uid in body["assignee_ids"]]
            if "reviewer_ids" in body:
                mr["reviewers"] = [{"id": uid} for uid in body["reviewer_ids"]]
            if "labels" in body:
                mr["labels"] = [s for s in body["labels"].split(",") if s] if isinstance(body["labels"], str) else list(body["labels"])
            mr["updated_at"] = "2026-12-03T00:01:00Z"
            return httpx.Response(200, json=mr)
        raise AssertionError(f"Unexpected operation: {method} {path}")


class RemediationMergeRequestTests(unittest.IsolatedAsyncioTestCase):
    def adapter(self, fixture):
        async def credentials(_provider):
            return {"base_url": "https://git.example.test", "token": "fixture-token",
                    "account_scope": "full"}

        adapter = GitLab(SimpleNamespace(credentials=credentials))
        original = httpx.AsyncClient
        transport = httpx.MockTransport(fixture.respond)
        return adapter, patch("app.integrations.gitlab.httpx.AsyncClient",
                 side_effect=lambda **kw: original(transport=transport, **kw))

    async def test_native_publication_rejects_moved_source_without_replacing_its_receipt(self):
        branch = "taskonaut/candidate"
        fixture = Fixture(default_sha="e" * 40)
        fixture.branches[branch] = NEXT
        adapter, transport = self.adapter(fixture)
        adapter.lifecycle = SimpleNamespace(
            publication_source_sha=COMMIT, prepare=AsyncMock(), acknowledge=AsyncMock(), observe=AsyncMock(),
        )
        with transport:
            with self.assertRaises(ConnectorError) as refusal:
                await adapter_call(adapter, "gitlab_create_merge_request", mr_args(branch))
            self.assertIs(refusal.exception.dispatched, False)
            self.assertEqual(fixture.post_mrs, 0)
            fixture.branches[branch] = COMMIT
            result = await adapter_call(adapter, "gitlab_create_merge_request", mr_args(branch))
        self.assertEqual((result["source_sha"], result["source_branch"]), (COMMIT, branch))
        self.assertEqual(fixture.post_mrs, 1)
        self.assertNotIn("source_sha", fixture.mr_bodies[0])
        self.assertEqual(adapter.lifecycle.prepare.await_args.args[1]["source_sha"], COMMIT)

    async def test_native_publication_never_repairs_a_contradictory_opening_ack_with_readback(self):
        fixture = Fixture()
        branch = "taskonaut/candidate"
        fixture.branches[branch] = COMMIT
        respond = fixture.respond

        def changed_ack(request):
            response = respond(request)
            if request.method == "POST":
                return httpx.Response(response.status_code, json={**response.json(), "sha": NEXT})
            return response

        fixture.respond = changed_ack
        adapter, transport = self.adapter(fixture)
        adapter.lifecycle = SimpleNamespace(
            publication_source_sha=COMMIT, prepare=AsyncMock(), acknowledge=AsyncMock(), observe=AsyncMock(),
        )
        with transport, self.assertRaisesRegex(ConnectorError, "conflict"):
            await adapter_call(adapter, "gitlab_create_merge_request", mr_args(branch))
        self.assertEqual(fixture.merge_requests[0]["sha"], COMMIT)
        self.assertEqual(adapter.lifecycle.acknowledge.await_args.args[0]["source_sha"], NEXT)
        adapter.lifecycle.observe.assert_awaited_once_with("conflict", "acknowledged_identity", None)
        self.assertEqual(fixture.post_mrs, 1)
        self.assertEqual(fixture.calls[-1], ("POST", f"/projects/{PROJECT}/merge_requests"))

    async def test_delivery_source_is_rechecked_before_merge_request(self):
        fixture = Fixture()
        branch = "taskonaut/fresh"
        fixture.branches[branch] = COMMIT
        adapter, client_patch = self.adapter(fixture)
        adapter.lifecycle = SimpleNamespace(
            delivery_constraint={"project_id": PROJECT, "target_ref": "main", "commit": {
                "project_id": PROJECT, "branch": branch, "id": COMMIT, "start_sha": BASE,
            }},
            prepare=AsyncMock(), acknowledge=AsyncMock(), observe=AsyncMock(),
        )
        with client_patch:
            fixture.branches[branch] = NEXT
            with self.assertRaises(ConnectorError):
                await adapter_call(adapter, "gitlab_create_merge_request", mr_args(branch))
            self.assertEqual(fixture.post_mrs, 0)
            fixture.branches[branch] = COMMIT
            fixture.merge_requests.append({"id": 8, "iid": 8, "source_branch": branch})
            with self.assertRaises(ConnectorError):
                await adapter_call(adapter, "gitlab_create_merge_request", mr_args(branch))
            self.assertEqual(fixture.post_mrs, 0)

    async def test_delivery_commit_ref_is_checked_before_mutation(self):
        fixture = Fixture()
        adapter, client_patch = self.adapter(fixture)
        adapter.lifecycle = SimpleNamespace(delivery_constraint={
            "project_id": PROJECT, "target_ref": "release", "commit": None,
        })
        arguments = {
            "project_id": PROJECT, "start_sha": BASE, "commit_message": "Implement plan",
            "actions": [{"action": "create", "file_path": "plan.txt", "content": "done"}],
        }
        with client_patch, self.assertRaises(ConnectorError) as refusal:
            await adapter_call(adapter, "gitlab_create_commit", arguments)
        self.assertIs(refusal.exception.dispatched, False)
        self.assertFalse(any(method == "POST" for method, _ in fixture.calls))

    async def test_delivery_commit_without_ack_stays_unknown(self):
        fixture = Fixture()
        adapter, client_patch = self.adapter(fixture)
        with client_patch:
            result = await adapter.reconcile_commit({"target_branch": "main"}, None, {})
        self.assertEqual(result, ("unknown", "insufficient_evidence", None))
        self.assertEqual(fixture.calls, [])

    async def test_delivery_merge_request_retains_confirmed_source_head(self):
        fixture = Fixture()
        branch = "taskonaut/fresh"
        fixture.branches[branch] = COMMIT
        respond = fixture.respond

        def delivery_response(request):
            response = respond(request)
            data = response.json()
            if isinstance(data, dict) and data.get("source_branch") == branch:
                data.update(source_project_id=int(PROJECT), target_project_id=int(PROJECT), sha=COMMIT)
                return httpx.Response(response.status_code, json=data)
            return response

        fixture.respond = delivery_response
        adapter, client_patch = self.adapter(fixture)
        adapter.lifecycle = SimpleNamespace(
            delivery_constraint={"project_id": PROJECT, "target_ref": "main", "commit": {
                "project_id": PROJECT, "branch": branch, "id": COMMIT, "start_sha": BASE,
            }},
            prepare=AsyncMock(), acknowledge=AsyncMock(), observe=AsyncMock(),
        )
        with client_patch:
            result = await adapter_call(adapter, "gitlab_create_merge_request", mr_args(branch))
        self.assertEqual(fixture.post_mrs, 1)
        self.assertEqual(result["source_sha"], COMMIT)

    async def test_delivery_merge_request_accepts_normalized_description(self):
        fixture = Fixture()
        branch = "taskonaut/fresh"
        fixture.branches[branch] = COMMIT
        respond = fixture.respond

        def delivery_response(request):
            response = respond(request)
            data = response.json()
            if isinstance(data, dict) and data.get("source_branch") == branch:
                data.update(source_project_id=int(PROJECT), target_project_id=int(PROJECT), sha=COMMIT)
                if isinstance(data.get("description"), str):
                    data["description"] = data["description"].rstrip("\n")
                return httpx.Response(response.status_code, json=data)
            return response

        fixture.respond = delivery_response
        adapter, client_patch = self.adapter(fixture)
        adapter.lifecycle = SimpleNamespace(
            delivery_constraint={"project_id": PROJECT, "target_ref": "main", "commit": {
                "project_id": PROJECT, "branch": branch, "id": COMMIT, "start_sha": BASE,
            }},
            prepare=AsyncMock(), acknowledge=AsyncMock(), observe=AsyncMock(),
        )
        with client_patch:
            result = await adapter_call(adapter, "gitlab_create_merge_request", mr_args(branch))
        self.assertEqual(fixture.post_mrs, 1)
        self.assertEqual(result["source_sha"], COMMIT)

    async def test_remediation_branch_requires_default_based_commit(self):
        fixture = Fixture()
        adapter, client_patch = self.adapter(fixture)
        with client_patch:
            merge_request = await adapter_call(adapter, "gitlab_create_merge_request", mr_args())
        self.assertEqual(fixture.post_mrs, 1)
        self.assertEqual(fixture.mr_bodies[0]["source_branch"], BRANCH)
        self.assertEqual(fixture.mr_bodies[0]["target_branch"], "main")
        self.assertEqual(merge_request["source_branch"], BRANCH)
        self.assertEqual(merge_request["target_branch"], "main")

    async def test_remediation_branch_refuses_moved_default_head(self):
        fixture = Fixture()
        adapter, client_patch = self.adapter(fixture)
        with client_patch:
            fixture.branches["main"] = NEXT
            with self.assertRaises(ConnectorError) as caught:
                await adapter_call(adapter, "gitlab_create_merge_request", mr_args())
        self.assertIs(caught.exception.dispatched, False)
        self.assertEqual(caught.exception.code, "stale_before_image")
        self.assertEqual(fixture.post_mrs, 0)

    async def test_remediation_branch_refuses_a_commit_from_another_base(self):
        fixture = Fixture()
        adapter, client_patch = self.adapter(fixture)
        with client_patch:
            fixture.commits[COMMIT]["parent_ids"] = [NEXT]
            with self.assertRaises(ConnectorError) as caught:
                await adapter_call(adapter, "gitlab_create_merge_request", mr_args())
        self.assertIs(caught.exception.dispatched, False)
        self.assertEqual(caught.exception.code, "stale_before_image")
        self.assertEqual(fixture.post_mrs, 0)

    async def test_remediation_branch_refuses_an_existing_merge_request(self):
        fixture = Fixture()
        fixture.merge_requests.append({
            "id": 999, "iid": 9, "project_id": int(PROJECT), "title": "Earlier",
            "description": "", "updated_at": "2026-12-03T00:00:00Z",
            "source_branch": BRANCH, "target_branch": "main", "state": "opened",
        })
        adapter, client_patch = self.adapter(fixture)
        with client_patch, self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "gitlab_create_merge_request", mr_args())
        self.assertIs(caught.exception.dispatched, False)
        self.assertEqual(caught.exception.code, "duplicate_merge_request")
        self.assertEqual(fixture.post_mrs, 0)

    async def test_remediation_branch_refuses_another_project_or_target(self):
        for mode in ["wrong_project", "wrong_target"]:
            with self.subTest(mode=mode):
                fixture = Fixture(served_project_id="8" if mode == "wrong_project" else None)
                adapter, client_patch = self.adapter(fixture)
                with client_patch:
                    arguments = mr_args(target_branch="release" if mode == "wrong_target" else "main")
                    with self.assertRaises(ConnectorError) as caught:
                        await adapter_call(adapter, "gitlab_create_merge_request", arguments)
                self.assertIs(caught.exception.dispatched, False)
                self.assertEqual(caught.exception.code, "wrong_project_or_default")
                self.assertEqual(fixture.post_mrs, 0)

    async def test_normal_branch_creation_is_unchanged(self):
        fixture = Fixture()
        adapter, client_patch = self.adapter(fixture)
        with client_patch:
            merge_request = await adapter_call(adapter, "gitlab_create_merge_request",
                                               mr_args(source_branch="feature/existing"))
        self.assertEqual(fixture.post_mrs, 1)
        self.assertEqual(merge_request["source_branch"], "feature/existing")

    async def test_create_and_update_mr_metadata_and_reconcile(self):
        fixture = Fixture()
        adapter, client_patch = self.adapter(fixture)
        with client_patch:
            created = await adapter_call(adapter, "gitlab_create_merge_request", {
                **mr_args(source_branch="feature/meta"),
                "assignee_ids": [5, 2, 5],
                "reviewer_ids": [2],
                "labels": ["security", "taskonaut", "security"],
            })
        self.assertEqual(fixture.mr_bodies[0]["assignee_ids"], [5, 2])
        self.assertEqual(fixture.mr_bodies[0]["reviewer_ids"], [2])
        self.assertEqual(fixture.mr_bodies[0]["labels"], "security,taskonaut")
        self.assertEqual(created["assignee_ids"], [2, 5])
        self.assertEqual(created["reviewer_ids"], [2])
        self.assertEqual(created["labels"], ["security", "taskonaut"])

        before = mr_fingerprint(mr_image(fixture.merge_requests[0], PROJECT, 1))
        with client_patch:
            updated = await adapter_call(adapter, "gitlab_update_merge_request", {
                "project_id": PROJECT,
                "iid": 1,
                "before_image": before,
                "reviewer_ids": [2, 7],
                "labels": [],
            })
        self.assertEqual(fixture.mr_bodies[1], {"reviewer_ids": [2, 7], "labels": ""})
        self.assertEqual(updated["reviewer_ids"], [2, 7])
        self.assertEqual(updated["labels"], [])

    async def test_mr_metadata_validation_and_token_guard(self):
        base = {"project_id": PROJECT, "source_branch": "feature/meta", "target_branch": "main", "title": "Fix"}
        for bad in (
            {"assignee_ids": [True]},
            {"reviewer_ids": [0]},
            {"labels": ["a,b"]},
            {"labels": ["  "]},
            {"labels": ["ok\nbad"]},
            {"labels": ["x" * 101]},
            {"labels": [f"l{i}" for i in range(21)]},
            {"reviewer_ids": list(range(1, 22))},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                Create(**base, **bad)
        with self.assertRaises(ValidationError):
            Update(project_id=PROJECT, iid=1, before_image="0" * 64, labels=None)
        with self.assertRaises(ValidationError):
            Update(project_id=PROJECT, iid=1, before_image="0" * 64)
        fixture = Fixture()
        adapter, client_patch = self.adapter(fixture)
        with client_patch, self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "gitlab_create_merge_request", {
                **mr_args(source_branch="feature/meta"),
                "labels": ["fixture-token"],
            })
        self.assertIs(caught.exception.dispatched, False)
        self.assertEqual(fixture.post_mrs, 0)

    async def test_create_mr_reconcile_reports_conflict_on_missing_reviewer(self):
        fixture = Fixture()
        original_respond = fixture.respond

        def drop_reviewer(request):
            resp = original_respond(request)
            if request.method == "GET" and request.url.path.endswith("/merge_requests/1"):
                data = json.loads(resp.content)
                data["reviewers"] = []
                return httpx.Response(200, json=data)
            return resp

        adapter, _ = self.adapter(fixture)
        original = httpx.AsyncClient
        transport = httpx.MockTransport(drop_reviewer)
        with (
            patch("app.integrations.gitlab.httpx.AsyncClient",
                  side_effect=lambda **kw: original(transport=transport, **kw)),
            self.assertRaises(ConnectorError) as caught,
        ):
            await adapter_call(adapter, "gitlab_create_merge_request", {
                **mr_args(source_branch="feature/meta"),
                "reviewer_ids": [2],
            })
        self.assertEqual(caught.exception.code, "outcome_conflict")


class RemediationInputTests(unittest.TestCase):
    def test_normal_model_tools_reject_a_finding_key_or_commit_override(self):
        create = {"project_id": PROJECT, "source_branch": "feature/existing", "target_branch": "main",
                  "title": "Fix"}
        commit = {"project_id": PROJECT, "start_sha": BASE, "commit_message": "Fix",
                  "actions": [{"action": "create", "file_path": "a.txt", "content": "x"}]}
        for invalid in [
            {**create, "finding_key": "trivy:CVE-2026-0001"},
            {**create, "commit_sha": COMMIT},
            {**commit, "finding_key": "trivy:CVE-2026-0001"},
        ]:
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                (Create if "source_branch" in invalid else CreateCommit).model_validate(invalid)


class RemediationAdmissionContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_plain_adapter_cannot_claim_a_host_receipt_or_load_credentials(self):
        async def credentials(_provider):
            return {"base_url": "https://git.example.test", "token": "fixture-token",
                    "account_scope": "full"}

        load_credentials = AsyncMock(wraps=credentials)
        adapter = GitLab(SimpleNamespace(credentials=load_credentials))
        with self.assertRaises(ConnectorError):
            await adapter_call(adapter, "gitlab_remediation_admit", {
                "project_id": "68", "findings": PACKET["findings"],
            })
        load_credentials.assert_not_called()

    def test_pilot_project_and_exact_complete_packet_are_required(self):
        RemediationAdmit.model_validate({"project_id": "68", "findings": PACKET["findings"]})
        with self.assertRaises(ValidationError):
            RemediationAdmit.model_validate({"project_id": "69", "findings": PACKET["findings"]})
        for invalid in [
            {**PACKET, "qualification": "historical"},
            {**PACKET, "outcome": "clean"},
            {**PACKET, "database": {"status": "stale"}},
            {**PACKET, "job": {**PACKET["job"], "tag": True}},
            {**PACKET, "target": {**PACKET["target"],
                                 "artifact_path": ".ci/reports/trivy/images/server/image.json"}},
            {**PACKET, "target": {**PACKET["target"], "artifact_size": 0}},
            {**PACKET, "findings": []},
            {**PACKET, "summary": {**PACKET["summary"], "findings": 2}},
            {**PACKET, "findings": [{**PACKET["findings"][0], "package": ""}]},
        ]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_current_default_trivy_packet(invalid)

    def test_stable_key_uses_the_exact_selector_and_excludes_evidence(self):
        packet = validate_current_default_trivy_packet(PACKET)
        destination = destination_identity("https://git.example.test", packet)
        finding = packet["findings"][0]
        key = finding_identity(destination, packet, finding)
        self.assertEqual(key, finding_identity(destination, packet, finding))
        self.assertEqual(remediation_target(key), "grant:gitlab/" + key)
        changed_revision = {
            **PACKET,
            "source_revision": NEXT,
            "default_branch": {**PACKET["default_branch"], "sha_before": NEXT, "sha_after": NEXT},
            "pipeline": {**PACKET["pipeline"], "sha": NEXT},
        }
        changed = validate_current_default_trivy_packet(changed_revision)
        self.assertEqual(key, finding_identity(destination, changed, changed["findings"][0]))
        rebuilt = "taskonaut-server@sha256:" + "2" * 64
        digest_packet = validate_current_default_trivy_packet({
            **PACKET, "target": {**PACKET["target"], "name": rebuilt, "digest": "sha256:" + "2" * 64},
            "findings": [{**PACKET["findings"][0], "surface": f"{rebuilt} (debian 12)"}],
        })
        self.assertEqual(key, finding_identity(destination, digest_packet, digest_packet["findings"][0]))
        self.assertNotEqual(key, finding_identity(
            destination, packet, {**finding, "advisory_id": "CVE-2026-0002"}))
        self.assertNotEqual(destination, destination_identity("https://other.example.test", packet))

    def test_host_only_operation_is_not_a_model_tool_path(self):
        from taskonaut.integrations.remediation_admission import requires_host_only

        self.assertTrue(requires_host_only("gitlab_remediation_admit"))
        self.assertFalse(requires_host_only("gitlab_create_commit"))


class RemediationEffectTests(unittest.TestCase):
    def scope(self, effects, targets=("grant:selected",)):
        grant = Grant(id="selected", kind="gitlab", revision=1, credential="", read_only=False)
        return grant, RunScope(
            session_id="session", turn_id="turn", actor_id="actor", model="test", grants=[grant],
            goal_contract=GoalContractSnapshot(
                generation=1, session_id="session", objective="Prepare remediation MR",
                terms=EngineeringGoalTerms(version=1, allowed_targets=targets,
                                           allowed_effects=effects, deadline=None,
                                           acceptance_phase="source")),
        )

    def test_remediation_keeps_write_and_publish_without_broad_effects(self):
        grant, allowed = self.scope(("write", "publish"))
        Goals.authorize_tool(allowed, "gitlab_create_commit", {"actions": [{"action": "create"}]},
                             [grant], grant_id=grant.id)
        Goals.authorize_tool(allowed, "gitlab_create_merge_request", {}, [grant], grant_id=grant.id)
        write_grant, write_only = self.scope(("write",))
        with self.assertRaises(PermissionError):
            Goals.authorize_tool(write_only, "gitlab_create_merge_request", {}, [write_grant],
                                 grant_id=write_grant.id)
        publish_grant, publish_only = self.scope(("publish",))
        with self.assertRaises(PermissionError):
            Goals.authorize_tool(publish_only, "gitlab_create_commit",
                                 {"actions": [{"action": "create"}]}, [publish_grant],
                                 grant_id=publish_grant.id)


if __name__ == "__main__":
    unittest.main()
