"""GitLab task changes use one pinned, isolated branch and observable outcomes."""

import hashlib
import json
import secrets
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from app.connector_errors import ConnectorError
from app.gitlab import CreateCommit, GitLab
from taskonaut.contracts import Grant, RunScope
from taskonaut.goal_contracts import EngineeringGoalTerms, GoalContractSnapshot
from taskonaut.goals import Goals
from pydantic import ValidationError

BASE = "a" * 40
INSTANCE = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


async def adapter_call(adapter, name, arguments):
    """Invoke one GitLab adapter for the single instance these cases admit."""
    return await adapter.call(name, arguments, instance_id=INSTANCE)
COMMIT = "b" * 40


class CommitTests(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, *, actions=None, mode="", project_id="7"):
        content = "replicas: 2\n"
        calls = []
        created = {}
        self.calls, self.created = calls, created
        actions = actions or [{"action": "create", "file_path": "deploy/service.yaml", "content": content}]
        credential = secrets.token_urlsafe(24)
        if mode == "credential_content":
            actions = [{**actions[0], "content": credential}]

        async def credentials(_provider):
            return {
                "base_url": "https://git.example.test",
                "account_scope": "full",
                "token": credential,
            }

        def respond(request):
            path = request.url.path.removeprefix("/api/v4")
            calls.append((request.method, path))
            if path == "/projects/7":
                return httpx.Response(200, json={"id": 7, "default_branch": "main"})
            if path == f"/projects/7/repository/commits/{BASE}":
                return httpx.Response(200, json={"id": BASE})
            if path == "/projects/7/repository/branches/main":
                return httpx.Response(200, json={"name": "main", "commit": {"id": "c" * 40 if mode == "stale_head" else BASE}})
            if "/repository/branches/" in path:
                if not created or mode in {"unavailable_readback", "post_rejected"}:
                    return httpx.Response(404)
                return httpx.Response(200, json={
                    "name": created["branch"], "protected": False, "commit": {"id": COMMIT},
                })
            if path == "/projects/7/repository/commits" and request.method == "POST":
                created.update(json.loads(request.content))
                if mode in {"lost_ack", "unavailable_readback"}:
                    raise httpx.ReadTimeout("Synthetic lost acknowledgement", request=request)
                if mode == "post_rejected":
                    return httpx.Response(403, json={"message": "Synthetic provider refusal"})
                if mode == "ack_mismatch":
                    return httpx.Response(201, json={
                        "id": COMMIT, "parent_ids": [BASE], "message": "Another commit message\n",
                    })
                return httpx.Response(201, json={
                    "id": COMMIT, "parent_ids": [BASE], "message": "Scale the sample service\n",
                })
            if path == f"/projects/7/repository/commits/{COMMIT}":
                return httpx.Response(200, json={
                    "id": COMMIT, "parent_ids": ["c" * 40 if mode == "wrong_parent" else BASE],
                    "message": "Scale the sample service\n",
                })
            if "/repository/files/" in path:
                if request.url.params["ref"] == BASE:
                    if actions[0]["action"] == "create" and mode != "existing_file":
                        return httpx.Response(404)
                    return httpx.Response(200, json={
                        "file_path": actions[0]["file_path"],
                        "last_commit_id": "c" * 40 if mode == "stale_file" else BASE,
                    })
                if actions[0]["action"] == "delete":
                    return httpx.Response(404)
                return httpx.Response(200, json={
                    "file_path": actions[0]["file_path"],
                    "content_sha256": "0" * 64 if mode == "wrong_content" else hashlib.sha256(content.encode()).hexdigest(),
                    "last_commit_id": COMMIT,
                })
            raise AssertionError(f"Unexpected operation: {request.method} {path}")

        client = httpx.AsyncClient
        transport = httpx.MockTransport(respond)
        adapter = GitLab(SimpleNamespace(credentials=credentials))
        with patch("app.gitlab.httpx.AsyncClient", side_effect=lambda **kw: client(transport=transport, **kw)):
            result = await adapter_call(adapter, "gitlab_create_commit", {
                "project_id": project_id, "start_sha": BASE,
                "commit_message": "Scale the sample service",
                "actions": actions,
            })
        return result

    async def test_creates_pinned_change_on_an_isolated_branch(self):
        result = await self.exercise()
        created, calls = self.created, self.calls
        self.assertEqual(result["id"], COMMIT)
        self.assertEqual(result["branch"], created["branch"])
        self.assertTrue(created["branch"].startswith("taskonaut/"))
        self.assertEqual(created["start_sha"], BASE)
        self.assertIs(created["force"], False)
        self.assertEqual(created["actions"][0]["content"], "replicas: 2\n")
        self.assertEqual(sum(method == "POST" for method, _ in calls), 1)
        self.assertFalse(result["atomic"])

    async def test_update_and_delete_use_exact_file_before_images(self):
        for action in [
            {"action": "update", "file_path": "deploy/service.yaml", "content": "replicas: 2\n", "last_commit_id": BASE},
            {"action": "delete", "file_path": "deploy/service.yaml", "last_commit_id": BASE},
        ]:
            with self.subTest(action=action["action"]):
                result = await self.exercise(actions=[action])
                self.assertEqual(result["id"], COMMIT)
                self.assertEqual(self.created["actions"], [action])

    async def test_updates_encoded_repository_paths(self):
        action = {
            "action": "update", "file_path": "docs/Release notes #2? 100%.md",
            "content": "replicas: 2\n", "last_commit_id": BASE,
        }
        result = await self.exercise(actions=[action])
        self.assertEqual(result["id"], COMMIT)
        self.assertEqual(self.created["actions"], [action])
        self.assertEqual(sum(method == "POST" for method, _ in self.calls), 1)

    async def test_stale_or_existing_preflight_sends_no_mutation(self):
        for mode in ["stale_head", "existing_file", "stale_file"]:
            with self.subTest(mode=mode):
                actions = None if mode != "stale_file" else [{
                    "action": "update", "file_path": "deploy/service.yaml", "content": "replicas: 2\n", "last_commit_id": BASE,
                }]
                with self.assertRaises(ConnectorError) as caught:
                    await self.exercise(actions=actions, mode=mode)
                self.assertIs(caught.exception.dispatched, False)
                self.assertFalse(any(method != "GET" for method, _ in self.calls))

    async def test_lost_ack_recovers_by_selected_branch_without_resending(self):
        result = await self.exercise(mode="lost_ack")
        self.assertEqual(result["id"], COMMIT)
        self.assertEqual(sum(method == "POST" for method, _ in self.calls), 1)

    async def test_unavailable_or_conflicting_readback_is_not_success(self):
        for mode in ["unavailable_readback", "wrong_parent", "wrong_content"]:
            with self.subTest(mode=mode):
                with self.assertRaises(ConnectorError) as caught:
                    await self.exercise(mode=mode)
                self.assertIs(caught.exception.dispatched, True)
                self.assertIn(caught.exception.code, {"outcome_unknown", "outcome_conflict"})
                self.assertEqual(sum(method == "POST" for method, _ in self.calls), 1)

    async def test_swallowed_post_failure_retains_bounded_diagnostic(self):
        cases = [
            ("post_rejected", "http_rejected", 403, "post"),
            ("lost_ack", "unusable_response", None, "post"),
            ("ack_mismatch", "ack_identity_mismatch", None, "ack"),
        ]
        for mode, reason, status, stage in cases:
            with self.subTest(mode=mode):
                events = []
                with patch("app.gitlab.log_event", create=True,
                           side_effect=lambda event, message, level="info", _sink=events, **fields:
                           _sink.append((event, message, level, fields))):
                    if mode == "post_rejected":
                        with self.assertRaises(ConnectorError) as caught:
                            await self.exercise(mode=mode)
                        self.assertEqual(caught.exception.code, "outcome_unknown")
                    else:
                        result = await self.exercise(mode=mode)
                        self.assertEqual(result["id"], COMMIT)
                self.assertEqual(len(events), 1)
                event, _message, level, fields = events[0]
                self.assertEqual(event, "connector.commit_dispatch_failure")
                self.assertEqual(level, "warn")
                self.assertEqual(fields["provider"], "gitlab")
                self.assertEqual(fields["operation"], "gitlab_create_commit")
                self.assertEqual(fields["stage"], stage)
                self.assertEqual(fields["reason"], reason)
                expected = {"provider", "operation", "stage", "reason"}
                if status is None:
                    self.assertNotIn("status_code", fields)
                else:
                    expected.add("status_code")
                    self.assertEqual(fields["status_code"], status)
                self.assertEqual(set(fields), expected)
                self.assertNotIn("Synthetic", repr(events[0]))
                self.assertEqual(sum(method == "POST" for method, _ in self.calls), 1)
                self.assertTrue(any(method == "GET" and "/repository/branches/" in path
                                    for method, path in self.calls))

    async def test_account_project_permission_refusal_has_no_fallback(self):
        calls = []
        async def credentials(_provider):
            return {"base_url": "https://git.example.test", "account_scope": "full", "token": "fixture-token"}
        def respond(request):
            calls.append((request.method, request.url.path))
            return httpx.Response(403, json={"message": "forbidden"})
        client = httpx.AsyncClient
        adapter = GitLab(SimpleNamespace(credentials=credentials))
        with patch("app.gitlab.httpx.AsyncClient", side_effect=lambda **kw: client(transport=httpx.MockTransport(respond), **kw)):
            with self.assertRaises(ConnectorError) as caught:
                await adapter_call(adapter, "gitlab_project", {"project_id": "9"})
        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(calls, [("GET", "/api/v4/projects/9")])

    async def test_credential_material_cannot_be_committed(self):
        with self.assertRaises(ConnectorError) as caught:
            await self.exercise(mode="credential_content")
        self.assertIs(caught.exception.dispatched, False)
        self.assertFalse(any(method == "POST" for method, _ in self.calls))

    async def test_branch_reads_validate_the_selected_name_and_sha(self):
        async def credentials(_provider):
            return {"base_url": "https://git.example.test", "account_scope": "full", "token": secrets.token_urlsafe(24)}

        client = httpx.AsyncClient
        for name in ["main", "another-branch"]:
            with self.subTest(returned_name=name):
                transport = httpx.MockTransport(lambda request, name=name: httpx.Response(200, json={
                    "name": name, "protected": True, "commit": {"id": BASE},
                }))
                adapter = GitLab(SimpleNamespace(credentials=credentials))
                with patch("app.gitlab.httpx.AsyncClient", side_effect=lambda transport=transport, **kw: client(transport=transport, **kw)):
                    if name == "main":
                        result = await adapter_call(adapter, "gitlab_repository_branch", {"project_id": "7", "branch": "main"})
                        self.assertEqual(result["commit"]["id"], BASE)
                    else:
                        with self.assertRaises(ConnectorError):
                            await adapter_call(adapter, "gitlab_repository_branch", {"project_id": "7", "branch": "main"})


class CommitInputTests(unittest.TestCase):
    def test_rejects_ambiguous_unbounded_or_injected_changes(self):
        action = {"action": "create", "file_path": "deploy/service.yaml", "content": "replicas: 2\n"}
        body = {"project_id": "7", "start_sha": BASE, "commit_message": "Prepare change", "actions": [action]}
        invalid = [
            {**body, "branch": "main"},
            {**body, "start_sha": "main"},
            {**body, "actions": [action, action]},
        ]
        invalid.extend({**body, "actions": [{**action, "file_path": path}]} for path in ["../secret", "/root/file", "a\\b", "a\nfile"])
        invalid.extend({**body, "actions": [value]} for value in [
            {**action, "action": "update"}, {**action, "action": "delete", "last_commit_id": BASE},
            {**action, "last_commit_id": BASE}, {**action, "content": None},
        ])
        invalid.append({**body, "actions": [{**action, "content": "x" * 200001}]})
        invalid.append({**body, "actions": [action] * 21})
        invalid.append({**body, "actions": [{**action, "file_path": str(i), "content": "€" * 100000} for i in range(2)]})
        for index, value in enumerate(invalid):
            with self.subTest(case=index), self.assertRaises(ValidationError):
                CreateCommit.model_validate(value)

    def test_engineering_allowances_do_not_hide_deletion_or_foreign_scope(self):
        grant = Grant(id="selected", kind="gitlab", revision=1, credential="", read_only=False)

        def scope(effects, targets=("grant:selected",)):
            return RunScope(session_id="session", turn_id="turn", actor_id="actor", model="test", grants=[grant],
                            goal_contract=GoalContractSnapshot(generation=1, session_id="session", objective="Prepare change",
                                terms=EngineeringGoalTerms(version=1, allowed_targets=targets, allowed_effects=effects,
                                                           deadline=None, acceptance_phase="source")))

        update = {"actions": [{"action": "update"}]}
        deletion = {"actions": [{"action": "delete"}]}
        Goals.authorize_tool(scope(("write",)), "gitlab_create_commit", update, [grant], grant_id=grant.id)
        with self.assertRaises(PermissionError):
            Goals.authorize_tool(scope(("write",)), "gitlab_create_commit", deletion, [grant], grant_id=grant.id)
        Goals.authorize_tool(scope(("write", "delete")), "gitlab_create_commit", deletion, [grant], grant_id=grant.id)
        with self.assertRaises(PermissionError):
            Goals.authorize_tool(scope(("delete",)), "gitlab_create_commit", deletion, [grant], grant_id=grant.id)
        with self.assertRaises(PermissionError):
            Goals.authorize_tool(scope(("write",), ("grant:other",)), "gitlab_create_commit", update, [grant], grant_id=grant.id)
        grant.read_only = True
        with self.assertRaises(PermissionError):
            Goals.authorize_tool(scope(("write", "delete")), "gitlab_create_commit", deletion, [grant], grant_id=grant.id)


if __name__ == "__main__":
    unittest.main()
