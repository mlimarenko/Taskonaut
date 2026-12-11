"""GitLab task changes use one pinned, isolated branch and observable outcomes."""

import asyncio
import base64
import hashlib
import json
import secrets
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from app.connector_errors import ConnectorError
from app.gitlab import CreateCommit, GitLab, GitLabRunProvenance
from pydantic import ValidationError

from taskonaut.contracts import Grant, RunScope
from taskonaut.goal_contracts import EngineeringGoalTerms, GoalContractSnapshot
from taskonaut.goals import Goals

BASE = "a" * 40
INSTANCE = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


async def adapter_call(adapter, name, arguments):
    """Invoke one GitLab adapter for the single instance these cases admit."""
    return await adapter.call(name, arguments, instance_id=INSTANCE)
COMMIT = "b" * 40


class CommitTests(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, *, actions=None, mode="", project_id="7", files=None, range_path=None,
                       message="Scale the sample service", provenance=None, branch=None, default="main",
                       occupied=(), create_barrier=None):
        content = "replicas: 2\n"
        calls = []
        created = {}
        self.calls, self.created = calls, created
        actions = actions or [{"action": "create", "file_path": "deploy/service.yaml", "content": content}]
        credential = secrets.token_urlsafe(24)
        if mode == "credential_content":
            actions = [{**actions[0], "content": credential}]
        if mode == "credential_subject":
            message = "Document " + credential

        async def credentials(_provider):
            return {
                "base_url": "https://git.example.test",
                "account_scope": "full",
                "token": credential,
            }

        async def respond(request):
            path = request.url.path.removeprefix("/api/v4")
            calls.append((request.method, path))
            if path == "/projects/7":
                return httpx.Response(200, json={"id": 7, "default_branch": default})
            if path == f"/projects/7/repository/commits/{BASE}":
                return httpx.Response(200, json={"id": BASE})
            if path == f"/projects/7/repository/branches/{default}":
                return httpx.Response(200, json={"name": default, "commit": {"id": "c" * 40 if mode == "stale_head" else BASE}})
            if "/repository/branches/" in path:
                name = path.split("/repository/branches/", 1)[1]
                if not created and (name == branch or name in occupied):
                    return httpx.Response(200, json={"name": name, "protected": False, "commit": {"id": BASE}})
                if not created or mode in {"unavailable_readback", "post_rejected"}:
                    if create_barrier is not None:
                        await create_barrier.wait()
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
                    "id": COMMIT, "parent_ids": [BASE], "message": message + "\n",
                })
            if path == f"/projects/7/repository/commits/{COMMIT}":
                return httpx.Response(200, json={
                    "id": COMMIT, "parent_ids": ["c" * 40 if mode == "wrong_parent" else BASE],
                    "message": message + "\n",
                })
            if "/repository/files/" in path:
                if files is not None:
                    file_path = path.split("/repository/files/", 1)[1]
                    before, after = files[file_path]
                    if request.url.params["ref"] == BASE:
                        raw = (f"{credential}\nold\n" if before is None else before).encode()
                        return httpx.Response(200, json={
                            "file_path": file_path, "last_commit_id": BASE,
                            "ref": BASE, "commit_id": BASE, "blob_id": "d" * 40,
                            "content_sha256": hashlib.sha256(raw).hexdigest(),
                            "content": base64.b64encode(raw).decode(), "encoding": "base64",
                            "size": len(raw),
                        })
                    self.assertEqual(request.url.params["ref"], COMMIT)
                    return httpx.Response(200, json={
                        "file_path": file_path,
                        "content_sha256": hashlib.sha256(after.encode()).hexdigest(),
                    })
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

        adapter = GitLab(SimpleNamespace(credentials=credentials))
        adapter.run_provenance = provenance
        arguments = {
            "project_id": project_id, "start_sha": BASE,
            "commit_message": message,
            "branch": branch,
        }
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with patch.object(adapter, "_client", return_value=client):
                if range_path is not None:
                    return await adapter_call(adapter, "gitlab_repository_file_patch", {
                        **arguments, "file_path": range_path, "start_line": 1, "end_line": 1, "replacement": "new\n",
                    })
                return await adapter_call(adapter, "gitlab_create_commit", {**arguments, "actions": actions})

    async def test_creates_pinned_change_on_an_isolated_branch(self):
        result = await self.exercise()
        created, calls = self.created, self.calls
        self.assertEqual(result["id"], COMMIT)
        self.assertEqual(result["branch"], created["branch"])
        self.assertRegex(created["branch"], r"^taskonaut/change-scale-the-sample-service-[0-9a-f]{16}$")
        self.assertEqual(created["start_sha"], BASE)
        self.assertIs(created["force"], False)
        self.assertEqual(created["actions"][0]["content"], "replicas: 2\n")
        self.assertEqual(sum(method == "POST" for method, _ in calls), 1)
        self.assertFalse(result["atomic"])

    async def test_names_new_branches_from_the_task_and_subject(self):
        effect = GitLabRunProvenance(turn_id="turn", session_url="", effect_id="c" * 64)
        default = "taskonaut/TSK-993-flow-timing"
        result = await self.exercise(message="docs(TSK-993): Flow timing", provenance=effect, default=default)
        self.assertEqual(self.created["branch"], f"{default}-{'c' * 16}")
        self.assertEqual(result["branch"], self.created["branch"])

        for subject, slug in (("Исправить конфигурацию", "service"), ("Déjà / .flow@{2}~:beta", "deja-flow-2-beta")):
            with self.subTest(subject=subject):
                await self.exercise(message=f"fix(TSK-1020): {subject}")
                self.assertRegex(self.created["branch"], rf"^taskonaut/TSK-1020-{slug}-[0-9a-f]{{16}}$")

    async def test_simultaneous_same_subject_commits_select_distinct_branches(self):
        message = "docs(TSK-993): Flow timing"
        barrier = asyncio.Barrier(2)

        async def publish(marker):
            effect = GitLabRunProvenance(turn_id="same-turn", session_url="", effect_id=marker * 64)
            return await self.exercise(message=message, provenance=effect, create_barrier=barrier)

        first, second = await asyncio.wait_for(asyncio.gather(publish("c"), publish("d")), timeout=5)
        self.assertEqual(first["branch"], f"taskonaut/TSK-993-flow-timing-{'c' * 16}")
        self.assertEqual(second["branch"], f"taskonaut/TSK-993-flow-timing-{'d' * 16}")

        effect = GitLabRunProvenance(turn_id="same-turn", session_url="", effect_id="c" * 64)
        with self.assertRaises(ConnectorError) as caught:
            await self.exercise(message=message, provenance=effect, occupied=(first["branch"],))
        self.assertIs(caught.exception.dispatched, False)
        self.assertFalse(any(method == "POST" for method, _ in self.calls))

    async def test_repair_uses_the_existing_branch_without_renaming_it(self):
        run = GitLabRunProvenance(turn_id="turn", session_url="", effect_id="c" * 64)
        branch = "taskonaut/prior-candidate"
        result = await self.exercise(message="Change the title", provenance=run, branch=branch)
        self.assertEqual(self.created["branch"], branch)
        self.assertEqual(result["branch"], branch)
        self.assertNotIn("start_sha", self.created)
        self.assertEqual(sum(method == "POST" for method, _ in self.calls), 1)

        with self.assertRaises(ConnectorError) as caught:
            await self.exercise(provenance=run, branch=branch, default=branch)
        self.assertIs(caught.exception.dispatched, False)
        self.assertFalse(any(method == "POST" for method, _ in self.calls))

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

    async def test_replaces_exact_anchors_in_two_files_in_one_commit(self):
        files = {
            "docs/en.md": ("Keep\r\nold\r\n", "Keep\r\nnew\r\n"),
            "docs/ru.md": ("До\nold\nПосле\n", "До\nnew\nПосле\n"),
        }
        edits = [self.exact_edit(path) for path in files]
        for mode in ("", "lost_ack"):
            with self.subTest(mode=mode):
                result = await self.exercise(actions=edits, files=files, mode=mode)
                self.assertEqual(result["id"], COMMIT)
                self.assertEqual(self.created["start_sha"], BASE)
                self.assertEqual(self.created["actions"], [
                    {"action": "update", "file_path": path, "last_commit_id": BASE, "content": after}
                    for path, (_, after) in files.items()
                ])
                self.assertEqual(sum(method == "POST" for method, _ in self.calls), 1)

    async def test_refuses_entire_commit_if_one_exact_file_is_ambiguous_or_unusable(self):
        for unavailable in ("different", "oldold", "old\x00", None):
            with self.subTest(unavailable=unavailable):
                files = {"first": ("old", "new"), "second": (unavailable, "new")}
                with self.assertRaises(ConnectorError) as caught:
                    await self.exercise(actions=[self.exact_edit(path) for path in files], files=files)
                self.assertIs(caught.exception.dispatched, False)
                self.assertFalse(any(method == "POST" for method, _ in self.calls))
        with self.assertRaises(ConnectorError) as caught:
            await self.exercise(actions=[self.exact_edit("overlap", anchor="aa")], files={"overlap": ("aaa", "newa")})
        self.assertIs(caught.exception.dispatched, False)
        self.assertFalse(any(method == "POST" for method, _ in self.calls))

    async def test_exact_output_bound_does_not_change_the_existing_line_range(self):
        body = "k" * 200000
        files = {"large.md": ("old\n" + body, "new\n" + body)}
        with self.assertRaises(ConnectorError) as caught:
            await self.exercise(actions=[self.exact_edit("large.md")], files=files)
        self.assertIn("content limit", str(caught.exception))
        self.assertIs(caught.exception.dispatched, False)
        self.assertFalse(any(method == "POST" for method, _ in self.calls))
        result = await self.exercise(files=files, range_path="large.md")
        self.assertEqual(result["id"], COMMIT)
        self.assertEqual(self.created["actions"][0]["content"], "new\n" + body)
        self.assertEqual(sum(method == "POST" for method, _ in self.calls), 1)

    @staticmethod
    def exact_edit(path, *, anchor="old"):
        return {
            "action": "update", "file_path": path, "last_commit_id": BASE,
            "replace_exact": {"anchor": anchor, "replacement": "new"},
        }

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
        with (
            patch("app.gitlab.httpx.AsyncClient", side_effect=lambda **kw: client(transport=httpx.MockTransport(respond), **kw)),
            self.assertRaises(ConnectorError) as caught,
        ):
            await adapter_call(adapter, "gitlab_project", {"project_id": "9"})
        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(calls, [("GET", "/api/v4/projects/9")])

    async def test_credential_material_cannot_be_committed(self):
        with self.assertRaises(ConnectorError) as caught:
            await self.exercise(mode="credential_content")
        self.assertIs(caught.exception.dispatched, False)
        self.assertFalse(any(method == "POST" for method, _ in self.calls))
        with self.assertRaises(ConnectorError) as caught:
            await self.exercise(mode="credential_subject")
        self.assertIs(caught.exception.dispatched, False)
        self.assertEqual(self.calls, [])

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
        exact = CommitTests.exact_edit("docs/entry.md")
        invalid.extend({**body, "actions": [value]} for value in [
            {**action, "replace_exact": exact["replace_exact"]},
            {**exact, "content": "not the same content source"},
            {**exact, "replace_exact": {"anchor": "", "replacement": "new"}},
            {**exact, "replace_exact": {"anchor": "same", "replacement": "same"}},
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
