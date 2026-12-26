"""GitLab task changes use one pinned, isolated branch and observable outcomes."""

import asyncio
import base64
import hashlib
import json
import secrets
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from app.connector_errors import ConnectorError
from app.integrations.gitlab import (
    COMMIT_EDITS,
    COMMIT_FILES,
    PATCH_PREPARATIONS,
    PREPARE_CI_REPAIR_OPERATION,
    PREPARE_COMMIT_OPERATION,
    PREPARE_REPAIR_OPERATION,
    CreateCommit,
    GitLab,
    GitLabRunProvenance,
    prepare_commit,
    repository_file,
)
from pydantic import ValidationError

from taskonaut.contracts import Grant, RunScope
from taskonaut.goal_contracts import EngineeringGoalTerms, GoalContractSnapshot
from taskonaut.goals import Goals

BASE = "a" * 40
MOVED = "c" * 40
INSTANCE = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


async def adapter_call(adapter, name, arguments):
    """Invoke one GitLab adapter for the single instance these cases admit."""
    return await adapter.call(name, arguments, instance_id=INSTANCE)
COMMIT = "b" * 40


class CommitTests(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, *, actions=None, mode="", project_id="7", files=None, range_path=None,
                       message="Scale the sample service", provenance=None, branch=None, default="main",
                       occupied=(), create_barrier=None, lifecycle=None, revisions=None,
                       materialized=False, default_head=BASE, head_files=None):
        content = "replicas: 2\n"
        calls = []
        created = {}
        self.calls, self.created = calls, created
        actions = actions or [{"action": "create", "file_path": "deploy/service.yaml", "content": content}]
        credential = secrets.token_urlsafe(24)
        head = MOVED if mode == "stale_head" else default_head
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
            if path in {f"/projects/7/repository/commits/{BASE}", f"/projects/7/repository/commits/{MOVED}"}:
                return httpx.Response(200, json={"id": path.rsplit("/", 1)[1]})
            if path == "/projects/7/repository/tree":
                self.assertEqual(request.url.params["ref"], head)
                self.assertEqual(request.url.params["recursive"], "true")
                return httpx.Response(200, json=[{"type": "blob", "path": "a", "mode": "100644", "id": head}])
            if path == "/projects/7/repository/archive.tar.gz":
                self.assertEqual(request.url.params["sha"], head)
                return httpx.Response(200, content=b"source")
            if path == f"/projects/7/repository/branches/{default}":
                if mode == "moved_during_checks" and calls.count(("GET", path)) > 1:
                    return httpx.Response(200, json={"name": default, "commit": {"id": MOVED}})
                return httpx.Response(200, json={"name": default, "commit": {"id": head}})
            if "/repository/branches/" in path:
                name = path.split("/repository/branches/", 1)[1]
                if not created and (name == branch or name in occupied):
                    return httpx.Response(200, json={
                        "name": name, "protected": False,
                        "commit": {"id": MOVED if mode == "stale_repair_branch" else BASE},
                    })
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
                        "id": COMMIT, "parent_ids": [head], "message": "Another commit message\n",
                    })
                return httpx.Response(201, json={
                    "id": COMMIT, "parent_ids": [head], "message": message + "\n",
                })
            if path == f"/projects/7/repository/commits/{COMMIT}":
                return httpx.Response(200, json={
                    "id": COMMIT, "parent_ids": [MOVED if mode == "wrong_parent" else head],
                    "message": message + "\n",
                })
            if "/repository/files/" in path:
                if files is not None:
                    file_path = path.split("/repository/files/", 1)[1]
                    before, after = files[file_path]
                    if request.url.params["ref"] == head:
                        raw_text = (f"{credential}\nold\n" if before is None else before)
                        if head_files is not None and file_path in head_files:
                            raw_text = head_files[file_path]
                        raw = raw_text.encode()
                        response = {
                            "file_path": file_path, "last_commit_id": (revisions or {}).get(file_path, BASE),
                            "ref": head, "commit_id": head, "blob_id": "d" * 40,
                            "content_sha256": hashlib.sha256(raw).hexdigest(),
                            "content": base64.b64encode(raw).decode(), "encoding": "base64",
                            "size": len(raw),
                        }
                        if mode == "exact_other_file":
                            response["file_path"] = "other.txt"
                        elif mode == "exact_other_ref":
                            response["ref"] = "release"
                        elif mode == "exact_other_commit":
                            response["commit_id"] = "f" * 40
                        elif mode == "exact_missing_revision":
                            response["last_commit_id"] = None
                        elif mode == "exact_invalid_revision":
                            response["last_commit_id"] = "nope"
                        return httpx.Response(200, json=response)
                    self.assertEqual(request.url.params["ref"], COMMIT)
                    return httpx.Response(200, json={
                        "file_path": file_path,
                        "content_sha256": hashlib.sha256(after.encode()).hexdigest(),
                    })
                if request.url.params["ref"] == head:
                    if actions[0]["action"] == "create":
                        if mode not in {"existing_file", "stale_head"}:
                            return httpx.Response(404)
                        return httpx.Response(200, json={"file_path": actions[0]["file_path"],
                                                         "last_commit_id": BASE})
                    if mode == "missing_file":
                        return httpx.Response(404)
                    return httpx.Response(200, json={
                        "file_path": actions[0]["file_path"],
                        "last_commit_id": MOVED if mode == "stale_file" else BASE,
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
        adapter.lifecycle = lifecycle
        adapter.run_provenance = provenance
        arguments = {
            "project_id": project_id, "start_sha": BASE,
            "commit_message": message,
            "branch": branch,
            **({"host_materialized": True} if materialized else {}),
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

    async def test_local_checks_guard_the_exact_published_change(self):
        lifecycle = AsyncMock()
        lifecycle.delivery_constraint = {
            "project_id": "7", "target_ref": "main", "check_session_id": INSTANCE,
        }
        receipt = {"base_sha": BASE, "passed": ["test"]}
        with patch("app.delivery_checks.check_delivery", return_value=receipt) as checks:
            result = await self.exercise(lifecycle=lifecycle)
            checks.assert_awaited_once_with(
                INSTANCE, "https://git.example.test", "7", BASE, b"source", self.created["actions"],
                hashlib.sha256(json.dumps({"a": ["100644", BASE]}).encode()).hexdigest(),
            )
            self.assertEqual(result["local_checks"], receipt)
            self.assertEqual(lifecycle.prepare.await_args.args[0]["local_checks"], receipt)
            with self.assertRaisesRegex(ConnectorError, "Branch changed"):
                await self.exercise(lifecycle=lifecycle, mode="moved_during_checks")
            self.assertFalse(self.created)
            checks.side_effect = ConnectorError("Local tests failed", dispatched=False)
            with self.assertRaisesRegex(ConnectorError, "Local tests failed") as failure:
                await self.exercise(lifecycle=lifecycle)
            self.assertFalse(failure.exception.dispatched)
            self.assertFalse(self.created)
            lifecycle.prepare.assert_awaited_once()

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

    async def test_generated_branch_uses_confirmed_claim_even_without_conventional_scope(self):
        run = GitLabRunProvenance("turn", "", "a" * 64, claimed_issue_key="WEB-123")
        for message in ("Fix search", "fix(web): Fix search", "fix(WEB-123): Fix search"):
            with self.subTest(message=message):
                result = await self.exercise(message=message, provenance=run)
                self.assertEqual(result["branch"], "taskonaut/WEB-123-fix-search-aaaaaaaaaaaaaaaa")
        with self.assertRaises(ConnectorError) as error:
            await self.exercise(message="fix(WEB-456): Fix search", provenance=run)
        self.assertFalse(error.exception.dispatched)
        self.assertFalse(self.calls)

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

    async def test_merge_request_read_can_require_an_isolated_repair_branch(self):
        async def credentials(_):
            return {"base_url": "https://git.example.test", "account_scope": "full", "token": "fixture-token"}

        adapter = GitLab(SimpleNamespace(credentials=credentials))
        for branch, require, allowed, issue_key in (
            ("fix/example", False, True, None),
            ("fix/example", True, False, None),
            ("taskonaut/example", True, True, None),
            ("taskonaut/WEB-123-list-0123456789abcdef", True, True, "WEB-123"),
            ("taskonaut/web-123-list-0123456789abcdef", True, True, "WEB-123"),
            ("taskonaut/WEB-1234-list-0123456789abcdef", True, True, "WEB-1234"),
            ("taskonaut/WEB-123extra-list-0123456789abcdef", True, True, None),
            ("taskonaut/change-WEB-123-list-0123456789abcdef", True, True, None),
            ("taskonaut/", True, False, None),
            (None, True, False, None),
        ):
            with self.subTest(branch=branch, require=require):
                args = {"project_id": "7", "iid": 8}
                if require:
                    args["require_repair_branch"] = True
                body = {"id": 80, "iid": 8, "project_id": 7, "title": "Draft: example", "description": None,
                        "updated_at": "2026-07-01T00:00:00Z", "source_branch": branch}
                if require:
                    body["branch_issue_key"] = "FOREIGN-1"
                with patch.object(adapter, "request", AsyncMock(return_value=(body, None))) as request:
                    if allowed:
                        result = await adapter_call(adapter, "gitlab_merge_request", args)
                        self.assertEqual(result["source_branch"], branch)
                        self.assertIn("before_image", result)
                        if require:
                            self.assertEqual(result["branch_issue_key"], issue_key)
                    else:
                        with self.assertRaises(ConnectorError) as error:
                            await adapter_call(adapter, "gitlab_merge_request", args)
                        self.assertEqual(error.exception.code, "invalid_repair_branch")
                    self.assertEqual(request.await_count, 1)
                    self.assertEqual(request.await_args.args[:2], ("GET", "/projects/7/merge_requests/8"))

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
        message = "docs(TSK-1114): Reuse the reviewed changes"
        bundle = self.prepared_bundle(edits, message=message)
        prepared = prepare_commit(PREPARE_COMMIT_OPERATION, self.prepare_args(bundle))
        self.assertEqual(prepared, {
            "actions": edits, "commit_message": message,
            "title": bundle["title"], "description": bundle["description"],
        })
        for mode in ("", "lost_ack"):
            with self.subTest(mode=mode):
                result = await self.exercise(actions=prepared["actions"], message=prepared["commit_message"],
                                             files=files, mode=mode)
                self.assertEqual(result["id"], COMMIT)
                self.assertEqual(self.created["start_sha"], BASE)
                self.assertEqual(self.created["actions"], [
                    {"action": "update", "file_path": path, "last_commit_id": BASE, "content": after}
                    for path, (_, after) in files.items()
                ])
                self.assertEqual(sum(method == "POST" for method, _ in self.calls), 1)

    @staticmethod
    def prepared_bundle(actions, *, message="fix(TSK-1114): Reuse the patch"):
        return {
            "project_id": 7, "start_sha": BASE, "actions": actions,
            "commit_message": message, "title": message, "description": "Задача: TSK-1114",
        }

    @staticmethod
    def prepare_args(bundle):
        return {
            "project_id": 7, "start_sha": BASE, "issue_key": "TSK-1114",
            "prepared_patch": json.dumps(bundle, ensure_ascii=False), "open_merge_requests": [],
        }

    def test_invalid_prepared_patch_never_dispatches_or_echoes_input(self):
        edit = self.exact_edit("docs/en.md")
        bundle = self.prepared_bundle([edit])
        args = self.prepare_args(bundle)
        cases = {
            "missing": {key: value for key, value in args.items() if key != "prepared_patch"},
            "blank": {**args, "prepared_patch": " "},
            "malformed": {**args, "prepared_patch": '"private-fixture'},
            "duplicate_field": {**args, "prepared_patch": args["prepared_patch"][:-1] + ', "title": "TSK-1114"}'},
            "duplicate_path": self.prepare_args({**bundle, "actions": [edit, edit]}),
            "no_description": self.prepare_args({key: value for key, value in bundle.items() if key != "description"}),
            "no_before_image": self.prepare_args({**bundle, "actions": [
                {key: value for key, value in edit.items() if key != "last_commit_id"}
            ]}),
            "unchanged_anchor": self.prepare_args({**bundle, "actions": [
                {**edit, "replace_exact": {"anchor": "same", "replacement": "same"}}
            ]}),
            "full_text": self.prepare_args({**bundle, "actions": [
                {"action": "update", "file_path": "docs/en.md", "last_commit_id": BASE, "content": "new"}
            ]}),
            "branch": self.prepare_args({**bundle, "branch": "taskonaut/unrelated"}),
            "project": self.prepare_args({**bundle, "project_id": 8}),
            "base": self.prepare_args({**bundle, "start_sha": "c" * 40}),
            "issue": self.prepare_args({**bundle, "title": "fix(TSK-11140): Wrong issue"}),
            "mixed_commit_issues": self.prepare_args({
                **bundle, "commit_message": "fix(TSK-999): Different task (TSK-1114)",
            }),
            "mixed_title_issues": self.prepare_args({
                **bundle, "title": "fix(TSK-999): Different task (TSK-1114)",
            }),
            "utf8_bound": self.prepare_args({**bundle, "description": "\u044f" * 34000}),
        }
        for label, inputs in cases.items():
            with self.subTest(label=label), self.assertRaises(ConnectorError) as caught:
                prepare_commit(PREPARE_COMMIT_OPERATION, inputs)
            self.assertEqual(caught.exception.code, "invalid_prepared_patch")
            self.assertIs(caught.exception.dispatched, False)
            self.assertEqual(str(caught.exception), "The prepared GitLab patch is invalid.")

    def test_prepared_patch_refuses_the_same_issue_in_a_verified_open_merge_request(self):
        args = self.prepare_args(self.prepared_bundle([self.exact_edit("docs/en.md")]))
        opened = {"project_id": 7, "state": "opened", "title": "Another change",
                  "description": None, "source_branch": "feat/tsk-11140-other"}
        unrelated = prepare_commit(PREPARE_COMMIT_OPERATION, {**args, "open_merge_requests": [opened]})
        self.assertEqual(len(unrelated["actions"]), 1)
        for matched in ({"source_branch": "feat/tsk-1114-delivery"}, {"title": "fix(TSK-1114): Existing"},
                        {"description": "Задача: TSK-1114"}):
            with self.subTest(field=next(iter(matched))), self.assertRaises(ConnectorError) as caught:
                prepare_commit(PREPARE_COMMIT_OPERATION, {**args, "open_merge_requests": [{**opened, **matched}]})
            self.assertEqual(caught.exception.code, "existing_issue_merge_request")
            self.assertIs(caught.exception.dispatched, False)

    async def test_prepare_commit_refuses_legacy_adapter_dispatch_without_credentials(self):
        credentials = AsyncMock(side_effect=AssertionError("Credential access"))
        adapter = GitLab(SimpleNamespace(credentials=credentials))
        for operation in PATCH_PREPARATIONS:
            with self.assertRaisesRegex(ConnectorError, "deterministic host visit") as caught:
                await adapter_call(adapter, operation, {})
            self.assertIs(caught.exception.dispatched, False)
        credentials.assert_not_awaited()

    async def test_exact_edits_share_one_before_image_and_one_update_per_file(self):
        files = {"first": ("éold!", "newnew!"), "second": ("old", "new")}
        edits = [self.exact_edit("first"), self.exact_edit("second"), self.exact_edit("first", anchor="é")]
        prepared = prepare_commit(PREPARE_COMMIT_OPERATION, self.prepare_args(self.prepared_bundle(edits)))
        result = await self.exercise(actions=prepared["actions"], files=files, mode="lost_ack")
        self.assertEqual(result["id"], COMMIT)
        self.assertEqual(self.created["actions"], [
            {"action": "update", "file_path": path, "last_commit_id": BASE, "content": after}
            for path, (_, after) in files.items()
        ])
        post = self.calls.index(("POST", "/projects/7/repository/commits"))
        self.assertEqual(self.calls[:post].count(("GET", "/projects/7/repository/files/first")), 1)
        self.assertEqual(sum(method == "POST" for method, _ in self.calls), 1)

    async def test_exact_edits_reject_overlap_chained_matches_and_cancelled_changes_before_post(self):
        for edits in ((("ab", "x"), ("bc", "y")), (("a", "x"), ("x", "y")), (("a", "ab"), ("b", ""))):
            with self.subTest(edits=edits):
                actions = [self.exact_edit("other")]
                actions.extend(self.exact_edit("file", anchor=a, replacement=b) for a, b in edits)
                with self.assertRaises(ConnectorError) as caught:
                    await self.exercise(actions=actions, files={"other": ("old", "new"), "file": ("abc", "")})
                self.assertIs(caught.exception.dispatched, False)
                self.assertFalse(any(method == "POST" for method, _ in self.calls))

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

    async def test_workspace_materialized_250k_file_commits_while_inline_cap_stays(self):
        from taskonaut.integrations.workspace_commit import resolve_workspace_commit

        body = "k" * (250 * 1024)
        request = CreateCommit.model_validate({
            "project_id": "7", "start_sha": BASE, "commit_message": "Update the large file",
            "actions": [{"action": "update", "file_path": "large.txt",
                         "workspace_path": "large.txt", "last_commit_id": BASE}],
        })

        async def read(path):
            self.assertEqual(path, "large.txt")
            return body.encode()

        resolved = await resolve_workspace_commit(request, read)
        self.assertEqual(resolved["actions"][0]["content"], body)
        self.assertNotIn("workspace_path", resolved["actions"][0])
        with self.assertRaises(ValidationError):
            CreateCommit.model_validate({
                "project_id": "7", "start_sha": BASE, "commit_message": "Update the large file",
                "actions": [{"action": "update", "file_path": "large.txt",
                             "content": body, "last_commit_id": BASE}],
            })
        result = await self.exercise(
            actions=resolved["actions"], files={"large.txt": ("old", body)}, materialized=True,
        )
        self.assertEqual(result["id"], COMMIT)
        self.assertEqual(self.created["actions"][0]["content"], body)
        self.assertEqual(sum(method == "POST" for method, _ in self.calls), 1)

    async def test_exact_large_materialized_files_are_committed_once(self):
        for size in (215755, 387129, 500000):
            with self.subTest(size=size):
                body = "k" * (size - 3)
                files = {"large.md": ("old" + body, "new" + body)}
                result = await self.exercise(actions=[self.exact_edit("large.md")], files=files)
                self.assertEqual(result["id"], COMMIT)
                self.assertEqual(self.created["actions"][0]["content"], files["large.md"][1])
                self.assertEqual(sum(method == "POST" for method, _ in self.calls), 1)

    async def test_large_line_range_patch_is_unchanged(self):
        body = "k" * 200000
        files = {"large.md": ("old\n" + body, "new\n" + body)}
        result = await self.exercise(files=files, range_path="large.md")
        self.assertEqual(result["id"], COMMIT)
        self.assertEqual(self.created["actions"][0]["content"], files["large.md"][1])
        self.assertEqual(sum(method == "POST" for method, _ in self.calls), 1)

    async def test_small_exact_edits_to_large_files_share_one_verified_commit(self):
        bodies = {"entry": "a" * 5000, "en": "b" * 440000, "ru": "ж" * 330000}
        files = {path: ("old" + body, "new" + body) for path, body in bodies.items()}
        actions = [self.exact_edit(path, revision=None) for path in files]
        result = await self.exercise(actions=actions, files=files)
        self.assertEqual(result["id"], COMMIT)
        self.assertEqual(self.created["actions"], [
            {"action": "update", "file_path": path, "last_commit_id": BASE, "content": after}
            for path, (_, after) in files.items()
        ])
        self.assertEqual(sum(method == "POST" for method, _ in self.calls), 1)

    async def test_exact_materialized_aggregate_utf8_bytes_are_bounded_before_post(self):
        files = {
            "first": ("old" + "k" * 1048573, "new" + "k" * 1048573),
            "second": ("old" + "€" * 349524, "new" + "€" * 349524),
            "third": ("old", "new"),
        }
        with self.assertRaises(ConnectorError) as caught:
            await self.exercise(actions=[self.exact_edit(path) for path in files], files=files)
        self.assertEqual(caught.exception.code, "commit_size_limit")
        self.assertIs(caught.exception.dispatched, False)
        self.assertFalse(any(method == "POST" for method, _ in self.calls))

    async def test_exact_update_must_fit_the_file_readback_budget(self):
        body = "к" * 524287
        files = {"first": ("old" + body, "new" + body)}
        with self.assertRaises(ConnectorError) as caught:
            await self.exercise(actions=[self.exact_edit("first")], files=files)
        self.assertEqual(caught.exception.code, "commit_file_size_limit")
        self.assertIs(caught.exception.dispatched, False)
        self.assertFalse(any(method == "POST" for method, _ in self.calls))

    @staticmethod
    def exact_edit(path, *, anchor="old", replacement="new", revision=BASE):
        action = {
            "action": "update", "file_path": path,
            "replace_exact": {"anchor": anchor, "replacement": replacement},
        }
        if revision is not None:
            action["last_commit_id"] = revision
        return action

    @staticmethod
    def read_range_digest(text, path, start_line, end_line):
        raw = text.encode()
        response = {
            "file_path": path, "ref": BASE, "commit_id": BASE, "last_commit_id": BASE,
            "blob_id": "d" * 40, "size": len(raw), "encoding": "base64",
            "content": base64.b64encode(raw).decode(),
            "content_sha256": hashlib.sha256(raw).hexdigest(),
        }
        read = repository_file(response, {
            "file_path": path, "ref": BASE,
            "ranges": [{"start_line": start_line, "end_line": end_line}],
        }, "")
        return read["content_ranges"][0]["range_sha256"], read["content_sha256"]

    @classmethod
    def range_edit(cls, path, before, start_line, end_line, replacement, *,
                   revision=BASE, file_sha=True):
        range_sha, whole_sha = cls.read_range_digest(before, path, start_line, end_line)
        edit = {"start_line": start_line, "end_line": end_line,
                "range_sha256": range_sha, "replacement": replacement}
        if file_sha is True:
            edit["file_sha256"] = whole_sha
        elif isinstance(file_sha, str):
            edit["file_sha256"] = file_sha
        action = {"action": "update", "file_path": path, "replace_exact": edit}
        if revision is not None:
            action["last_commit_id"] = revision
        return action

    async def test_verified_ranges_replace_large_blocks_from_a_pinned_read(self):
        files = {
            "docs/en.md": (
                "Header\r\nold one\r\nold two\r\n",
                "Header\r\nnew one\r\nnew two\r\n",
            ),
            "docs/ru.md": (
                "До\nold\nПосле",
                "До\nновый\nПосле",
            ),
        }
        actions = [
            self.range_edit("docs/en.md", files["docs/en.md"][0], 2, 3,
                            "new one\r\nnew two\r\n", revision=None, file_sha=True),
            self.range_edit("docs/ru.md", files["docs/ru.md"][0], 2, 2,
                            "новый\n", revision=BASE, file_sha=False),
        ]
        result = await self.exercise(actions=actions, files=files)
        self.assertEqual(result["id"], COMMIT)
        self.assertEqual(self.created["actions"], [
            {"action": "update", "file_path": path, "last_commit_id": BASE, "content": after}
            for path, (_, after) in files.items()
        ])
        post = self.calls.index(("POST", "/projects/7/repository/commits"))
        self.assertEqual(sum(method == "GET" and "/repository/files/" in path for method, path in self.calls[:post]), 2)
        self.assertEqual(sum(method == "POST" for method, _ in self.calls), 1)

    async def test_large_range_replacement_does_not_repeat_old_text(self):
        old = ("old block " * 560)
        before = "keep\n" + old + "\nend"
        after = "keep\nnew block\nend"
        action = self.range_edit("docs/large.md", before, 2, 2, "new block\n", revision=None)
        self.assertNotIn(old, json.dumps(action))
        result = await self.exercise(actions=[action], files={"docs/large.md": (before, after)})
        self.assertEqual(result["id"], COMMIT)
        self.assertEqual(self.created["actions"], [
            {"action": "update", "file_path": "docs/large.md", "last_commit_id": BASE, "content": after},
        ])
        self.assertEqual(sum(method == "POST" for method, _ in self.calls), 1)

    async def test_range_and_anchor_edits_apply_together_once_in_any_order(self):
        before = "a\r\nb\r\nc\r\nd"
        after = "A\r\nB\r\nC\r\nD"
        actions = [
            self.range_edit("docs/mixed.md", before, 3, 4, "C\r\nD", revision=BASE),
            self.exact_edit("docs/mixed.md", anchor="b\r\n", replacement="B\r\n"),
            self.range_edit("docs/mixed.md", before, 1, 1, "A\r\n", revision=BASE),
        ]
        result = await self.exercise(actions=actions, files={"docs/mixed.md": (before, after)})
        self.assertEqual(result["id"], COMMIT)
        self.assertEqual(self.created["actions"], [
            {"action": "update", "file_path": "docs/mixed.md", "last_commit_id": BASE, "content": after},
        ])
        post = self.calls.index(("POST", "/projects/7/repository/commits"))
        self.assertEqual(
            sum(method == "GET" and "/repository/files/" in path for method, path in self.calls[:post]), 1,
        )
        self.assertEqual(sum(method == "POST" for method, _ in self.calls), 1)

    async def test_range_refusals_happen_before_post(self):
        before = "one\r\ntwo\r\nthree"
        after = "one\r\nTWO\r\nthree"
        good = self.range_edit("docs/refuse.md", before, 2, 2, "TWO\r\n", revision=None)
        wrong_range = {**good, "replace_exact": {**good["replace_exact"], "range_sha256": "f" * 64}}
        wrong_file = {**good, "replace_exact": {**good["replace_exact"], "file_sha256": "f" * 64}}
        wrong_revision = {**good, "last_commit_id": "e" * 40,
                          "replace_exact": {**good["replace_exact"], "file_sha256": None}}
        wrong_revision["replace_exact"].pop("file_sha256")
        outside = {**good, "replace_exact": {**good["replace_exact"], "end_line": 9,
                  "range_sha256": hashlib.sha256(b"two\r\nthree").hexdigest()}}
        unchanged = self.range_edit("docs/refuse.md", before, 2, 2, "two\r\n", revision=None)
        mixed_unchanged = [
            unchanged,
            self.exact_edit("docs/refuse.md", anchor="one\r\n", replacement="ONE\r\n", revision=None),
        ]
        cases = [
            ("range_digest", [wrong_range], {}),
            ("file_digest", [wrong_file], {}),
            ("revision", [wrong_revision], {"revisions": {"docs/refuse.md": "d" * 40}}),
            ("outside", [outside], {}),
            ("stale_head", [good], {"default_head": MOVED, "head_files": {"docs/refuse.md": "changed\r\n"}}),
            ("unchanged", [unchanged], {}),
            ("mixed_unchanged", mixed_unchanged, {}),
        ]
        for label, actions, options in cases:
            with self.subTest(label=label):
                with self.assertRaises(ConnectorError) as caught:
                    await self.exercise(
                        actions=actions, files={"docs/refuse.md": (before, after)}, **options,
                    )
                self.assertIs(caught.exception.dispatched, False)
                self.assertFalse(any(method == "POST" for method, _ in self.calls))

        overlap_cases = [
            ("range_overlap", [
                self.range_edit("docs/refuse.md", before, 1, 2, "ONE\r\nTWO\r\n", revision=BASE),
                self.range_edit("docs/refuse.md", before, 2, 3, "TWO\r\nTHREE", revision=BASE),
            ]),
            ("anchor_overlap", [
                self.range_edit("docs/refuse.md", before, 2, 2, "TWO\r\n", revision=BASE),
                self.exact_edit("docs/refuse.md", anchor="two\r\n", replacement="TWO\r\n", revision=BASE),
            ]),
        ]
        for label, actions in overlap_cases:
            with self.subTest(label=label):
                with self.assertRaises(ConnectorError) as caught:
                    await self.exercise(actions=actions, files={"docs/refuse.md": (before, after)})
                self.assertIs(caught.exception.dispatched, False)
                self.assertFalse(any(method == "POST" for method, _ in self.calls))

    def test_range_replacement_schema_requires_strong_proof_and_valid_bounds(self):
        base = {"project_id": "7", "start_sha": BASE, "commit_message": "Update file"}
        before = "one\ntwo\n"
        good = self.range_edit("docs/file.md", before, 1, 1, "ONE\n", revision=None)
        CreateCommit.model_validate({**base, "actions": [good]})
        explicit = self.range_edit("docs/file.md", before, 1, 1, "ONE\n", revision=BASE, file_sha=False)
        CreateCommit.model_validate({**base, "actions": [explicit]})
        bad_edits = [
            {"start_line": 1, "end_line": 1, "range_sha256": "a" * 64, "replacement": "x"},
            {"start_line": 1, "end_line": 1, "range_sha256": "A" * 64, "file_sha256": "b" * 64,
             "replacement": "x"},
            {"start_line": 0, "end_line": 1, "range_sha256": "a" * 64, "file_sha256": "b" * 64,
             "replacement": "x"},
            {"start_line": 2, "end_line": 1, "range_sha256": "a" * 64, "file_sha256": "b" * 64,
             "replacement": "x"},
            {"start_line": 1, "end_line": 1, "range_sha256": "a" * 64, "file_sha256": "b" * 64,
             "replacement": "x\x00y"},
            {"start_line": 1, "end_line": 1, "range_sha256": "a" * 64, "file_sha256": "b" * 64,
             "anchor": "one", "replacement": "x"},
            {"start_line": 1, "end_line": 1, "range_sha256": "a" * 64, "file_sha256": "b" * 64,
             "replacement": "x" * 200001},
        ]
        for edit in bad_edits:
            with self.subTest(edit=edit), self.assertRaises(ValidationError):
                CreateCommit.model_validate({**base, "actions": [{
                    "action": "update", "file_path": "docs/file.md", "replace_exact": edit,
                }]})
        for action in (
            {**good, "action": "create", "replace_exact": {k: v for k, v in good["replace_exact"].items()}},
            {**good, "action": "delete"},
            {**good, "content": "full content"},
            {**good, "replace_exact": {k: v for k, v in good["replace_exact"].items() if k != "file_sha256"}},
        ):
            with self.subTest(action=action), self.assertRaises(ValidationError):
                CreateCommit.model_validate({**base, "actions": [action]})
        with self.assertRaises(ValidationError):
            CreateCommit.model_validate({**base, "actions": [good, good]})
        overlapping_model = [
            self.range_edit("docs/file.md", before, 1, 2, "x\n", revision=BASE),
            self.range_edit("docs/file.md", before, 2, 2, "y\n", revision=BASE),
        ]
        CreateCommit.model_validate({**base, "actions": overlapping_model})

    async def test_terminal_delivery_refuses_range_updates_without_materialized_content(self):
        lifecycle = AsyncMock()
        lifecycle.delivery_constraint = {"project_id": "7", "target_ref": "main"}
        with self.assertRaisesRegex(ConnectorError, "Terminal delivery requires materialized commit actions") as caught:
            await self.exercise(
                actions=[self.range_edit("docs/en.md", "old\n", 1, 1, "new\n", revision=None)],
                files={"docs/en.md": ("old\n", "new\n")}, lifecycle=lifecycle,
            )
        self.assertIs(caught.exception.dispatched, False)
        self.assertFalse(any(method == "POST" for method, _ in self.calls))

    async def test_exact_update_may_omit_last_commit_id_and_sends_verified_provider_revision(self):
        files = {
            "first": ("Keep\nold\n", "Keep\nnew\n"),
            "second": ("До\nold\nПосле\n", "До\nnew\nПосле\n"),
        }
        revisions = {"first": "e" * 40, "second": "f" * 40}
        actions = [self.exact_edit(path, revision=None) for path in files]
        result = await self.exercise(actions=actions, files=files, revisions=revisions)
        self.assertEqual(result["id"], COMMIT)
        self.assertEqual(self.created["actions"], [
            {"action": "update", "file_path": path, "last_commit_id": revisions[path], "content": after}
            for path, (_, after) in files.items()
        ])
        post = self.calls.index(("POST", "/projects/7/repository/commits"))
        self.assertEqual(
            sum(method == "GET" and "/repository/files/" in path for method, path in self.calls[:post]), 2,
        )
        self.assertEqual(sum(method == "POST" for method, _ in self.calls), 1)

    async def test_repeated_exact_updates_may_omit_last_commit_id_and_send_one_verified_update(self):
        revision = "e" * 40
        result = await self.exercise(
            actions=[
                self.exact_edit("first", anchor="old", replacement="new", revision=None),
                self.exact_edit("first", anchor="é", replacement="new", revision=None),
            ],
            files={"first": ("éold!", "newnew!")}, revisions={"first": revision},
        )
        self.assertEqual(result["id"], COMMIT)
        self.assertEqual(self.created["actions"], [
            {"action": "update", "file_path": "first", "last_commit_id": revision, "content": "newnew!"},
        ])
        post = self.calls.index(("POST", "/projects/7/repository/commits"))
        self.assertEqual(self.calls[:post].count(("GET", "/projects/7/repository/files/first")), 1)
        self.assertEqual(sum(method == "POST" for method, _ in self.calls), 1)

    async def test_many_edits_in_one_commit_are_bounded_by_distinct_file_count(self):
        total = COMMIT_FILES + 1
        edits = [self.exact_edit(f"page{i % 8}", anchor=f"[{i}]", replacement=f"({i})", revision=None)
                 for i in range(total)]
        files = {}
        for i in range(8):
            before = "".join(f"[{j}]" for j in range(i, total, 8))
            files[f"page{i}"] = (before, before.replace("[", "(").replace("]", ")"))
        await self.exercise(actions=edits, files=files, revisions=dict.fromkeys(files, BASE))
        self.assertEqual([(a["file_path"], a["content"]) for a in self.created["actions"]],
                         [(path, after) for path, (_, after) in files.items()])
        self.assertEqual(sum(method == "POST" for method, _ in self.calls), 1)

    async def test_exact_update_rejects_wrong_supplied_or_unattested_provider_revision_without_post(self):
        files = {"first": ("old", "new")}
        revision = "e" * 40
        cases = [
            ("wrong supplied", [self.exact_edit("first", revision="c" * 40)], {"first": revision}, ""),
            ("other file", [self.exact_edit("first", revision=None)], {"first": revision}, "exact_other_file"),
            ("other ref", [self.exact_edit("first", revision=None)], {"first": revision}, "exact_other_ref"),
            ("other commit", [self.exact_edit("first", revision=None)], {"first": revision}, "exact_other_commit"),
            ("missing revision", [self.exact_edit("first", revision=None)], {"first": None}, "exact_missing_revision"),
            ("invalid revision", [self.exact_edit("first", revision=None)], {"first": revision}, "exact_invalid_revision"),
        ]
        for label, actions, revisions, mode in cases:
            with self.subTest(label=label):
                with self.assertRaises(ConnectorError) as caught:
                    await self.exercise(actions=actions, files=files, revisions=revisions, mode=mode)
                self.assertIs(caught.exception.dispatched, False)
                self.assertFalse(any(method == "POST" for method, _ in self.calls))

    async def test_terminal_delivery_still_refuses_exact_updates_without_materialized_content(self):
        lifecycle = AsyncMock()
        lifecycle.delivery_constraint = {"project_id": "7", "target_ref": "main"}
        with self.assertRaisesRegex(ConnectorError, "Terminal delivery requires materialized commit actions") as caught:
            await self.exercise(
                actions=[self.exact_edit("first", revision=None)],
                files={"first": ("old", "new")}, lifecycle=lifecycle,
            )
        self.assertIs(caught.exception.dispatched, False)
        self.assertFalse(any(method == "POST" for method, _ in self.calls))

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

    async def test_moved_default_rebases_initial_commit_after_revalidating_actions(self):
        lifecycle = AsyncMock()
        lifecycle.delivery_constraint = None
        result = await self.exercise(default_head=MOVED, lifecycle=lifecycle)
        self.assertEqual(self.created["start_sha"], MOVED)
        self.assertEqual(result["start_sha"], MOVED)
        self.assertEqual(self.created["actions"][0]["content"], "replicas: 2\n")
        self.assertEqual(sum(method == "POST" for method, _ in self.calls), 1)
        self.assertEqual(lifecycle.prepare.await_args.args[0], {"source_sha": MOVED})
        self.assertEqual(lifecycle.prepare.await_args.args[1]["start_sha"], MOVED)
        self.assertEqual(lifecycle.acknowledge.await_args.args[0]["start_sha"], MOVED)
        self.assertEqual(lifecycle.observe.await_args.args[2]["start_sha"], MOVED)

        files = {"docs/en.md": ("Keep\nold\n", "Keep\nnew\n")}
        result = await self.exercise(
            actions=[self.exact_edit("docs/en.md")], files=files, default_head=MOVED,
        )
        self.assertEqual(self.created["start_sha"], MOVED)
        self.assertEqual(result["start_sha"], MOVED)
        self.assertEqual(self.created["actions"], [
            {"action": "update", "file_path": "docs/en.md", "last_commit_id": BASE, "content": "Keep\nnew\n"},
        ])
        self.assertEqual(sum(method == "POST" for method, _ in self.calls), 1)

    async def test_unsafe_moved_default_refuses_stale_actions_without_post(self):
        update = [{
            "action": "update", "file_path": "deploy/service.yaml",
            "content": "replicas: 2\n", "last_commit_id": BASE,
        }]
        cases = [
            ("changed_revision", {"mode": "stale_file", "actions": update}),
            ("create_exists", {"mode": "existing_file"}),
            ("missing_file", {"mode": "missing_file", "actions": update}),
            ("missing_anchor", {
                "actions": [self.exact_edit("docs/en.md")],
                "files": {"docs/en.md": ("old\n", "new\n")},
                "head_files": {"docs/en.md": "changed\n"},
            }),
            ("ambiguous_anchor", {
                "actions": [self.exact_edit("docs/en.md")],
                "files": {"docs/en.md": ("old\n", "new\n")},
                "head_files": {"docs/en.md": "old old\n"},
            }),
        ]
        for label, options in cases:
            with self.subTest(label=label):
                with self.assertRaises(ConnectorError) as caught:
                    await self.exercise(default_head=MOVED, **options)
                self.assertIs(caught.exception.dispatched, False)
                self.assertEqual(caught.exception.code, "stale_before_image")
                self.assertFalse(any(method != "GET" for method, _ in self.calls))

    async def test_delivery_and_repair_commits_keep_their_exact_start_sha(self):
        lifecycle = AsyncMock()
        lifecycle.delivery_constraint = {"project_id": "7", "target_ref": "main"}
        with self.assertRaises(ConnectorError) as caught:
            await self.exercise(default_head=MOVED, lifecycle=lifecycle)
        self.assertIs(caught.exception.dispatched, False)
        self.assertEqual(caught.exception.code, "stale_before_image")
        self.assertFalse(any(method != "GET" for method, _ in self.calls))
        lifecycle.prepare.assert_not_awaited()

        with self.assertRaises(ConnectorError) as caught:
            await self.exercise(branch="taskonaut/prior-candidate", mode="stale_repair_branch")
        self.assertIs(caught.exception.dispatched, False)
        self.assertEqual(caught.exception.code, "stale_before_image")
        self.assertFalse(any(method != "GET" for method, _ in self.calls))

    async def test_remediation_commit_refuses_moved_default_head(self):
        calls = []
        async def credentials(_provider):
            return {"base_url": "https://git.example.test", "account_scope": "full", "token": "fixture-token"}
        async def respond(request):
            path = request.url.path.removeprefix("/api/v4")
            calls.append((request.method, path))
            if path == "/projects/68":
                return httpx.Response(200, json={
                    "id": 68, "default_branch": "develop",
                    "path_with_namespace": "piping-space/products/taskonaut",
                })
            if path == "/projects/68/repository/branches/develop":
                return httpx.Response(200, json={"name": "develop", "commit": {"id": MOVED}})
            raise AssertionError(f"Unexpected operation: {request.method} {path}")

        adapter = GitLab(SimpleNamespace(credentials=credentials))
        config = adapter.configuration({
            "base_url": "https://git.example.test", "token": "fixture-token", "account_scope": "full",
        })
        finding_key = "d" * 64
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with patch.object(adapter, "_client", return_value=client), \
                    self.assertRaises(ConnectorError) as caught:
                await adapter.create_commit({
                    "project_id": "68", "start_sha": BASE, "target_branch": "develop",
                    "commit_message": "Fix finding",
                    "actions": [{"action": "create", "file_path": "a.txt", "content": "fixed\n"}],
                }, config, finding_key=finding_key)
        self.assertIs(caught.exception.dispatched, False)
        self.assertEqual(caught.exception.code, "stale_before_image")
        self.assertFalse(any(method != "GET" for method, _ in calls))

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
                with patch("app.integrations.gitlab.log_event", create=True,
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
            patch("app.integrations.gitlab.httpx.AsyncClient", side_effect=lambda **kw: client(transport=httpx.MockTransport(respond), **kw)),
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
                    "name": name, "protected": True, "commit": {"id": BASE}, "head_sha": "f" * 40,
                }))
                adapter = GitLab(SimpleNamespace(credentials=credentials))
                with patch("app.integrations.gitlab.httpx.AsyncClient", side_effect=lambda transport=transport, **kw: client(transport=transport, **kw)):
                    if name == "main":
                        result = await adapter_call(adapter, "gitlab_repository_branch", {"project_id": "7", "branch": "main"})
                        self.assertEqual(result["commit"]["id"], BASE)
                        self.assertEqual(result["head_sha"], BASE)
                    else:
                        with self.assertRaises(ConnectorError):
                            await adapter_call(adapter, "gitlab_repository_branch", {"project_id": "7", "branch": "main"})


class CommitInputTests(unittest.TestCase):
    def test_ci_repair_binds_bounded_exact_edits_to_failed_job(self):
        actions = [CommitTests.exact_edit("src/a", revision=None),
                   CommitTests.exact_edit("src/b", revision=None),
                   CommitTests.exact_edit("src/a", anchor="other", revision=None)]
        job = {"id": 41, "kind": "job", "status": "failed", "allow_failure": False,
               "failure_reason": "script_failure"}
        ci = {"project_id": "7", "sha": BASE, "complete": True, "state": "failed",
              "required": [job], "advisory": []}
        args = {"project_id": "7", "start_sha": BASE, "issue_key": "TASK-10", "ci": ci,
                "bucket": "required", "job_index": 0, "job_id": 41, "finding": "Two related errors",
                "commit_message": "fix(TASK-10): correct errors", "actions": actions}
        def prepare(**changes):
            return prepare_commit(PREPARE_CI_REPAIR_OPERATION, {**args, **changes})

        self.assertEqual(prepare(), {"actions": actions, "commit_message": args["commit_message"]})
        advisory_job = {**job, "allow_failure": True}
        self.assertEqual(prepare(bucket="advisory", ci={**ci, "state": "advisory_only",
                         "required": [], "advisory": [advisory_job]})["actions"], actions)
        invalid_ci = [
            {**ci, "complete": False}, {**ci, "complete": 1}, {**ci, "sha": COMMIT},
            {**ci, "project_id": "8"}, {**ci, "state": "ready"}, {**ci, "required": [job, job]},
            *[{**ci, "required": [{**job, **change}]} for change in (
                {"id": True}, {"kind": "bridge"}, {"status": "success"},
                {"failure_reason": "runner_system_failure"}, {"allow_failure": 0},
            )],
            {**ci, "required": None},
        ]
        changes = ([{"ci": value} for value in invalid_ci] +
                   [{"job_id": 42}, {"job_id": True}, {"job_index": True}, {"job_index": 1},
                    {"finding": "  "}, {"issue_key": "TASK-1"}, {"branch": "main"},
                    {"bucket": "advisory", "ci": {**ci, "state": "advisory_only",
                     "advisory": [advisory_job]}},
                    {"actions": [{"action": "update", "file_path": "src/a", "content": "full",
                                  "last_commit_id": BASE}]},
                    {"actions": [actions[0], actions[0]]},
                    {"actions": [CommitTests.exact_edit("src/a", anchor=str(i)) for i in range(COMMIT_EDITS + 1)]}])
        changes += [{"actions": [CommitTests.exact_edit(path)]} for path in (
            ".gitlab-ci.yml", "sub/.gitlab-ci.yaml", ".gitlab/jobs.yml", "sub/.gitlab/jobs.yml")]
        for change in changes:
            with self.subTest(change=change), self.assertRaises(ConnectorError):
                prepare(**change)

    def test_reviewed_edits_cover_all_rejected_files_then_documented_additions_at_the_exact_head(self):
        def prepare(arguments):
            return prepare_commit(PREPARE_REPAIR_OPERATION, arguments)

        paths = ["router.ts", "notice.ts", "list.tsx", "editor.test.tsx"]
        actions = [CommitTests.exact_edit(path, revision=None) for path in paths]
        actions.append(CommitTests.exact_edit(paths[0], anchor="other", revision=None))
        finding = {"file": paths[0], "related_files": paths[1:]}
        result = {"state": "failed", "error_code": "child_failure",
                  "mapped_data": {"reviewed_head_sha": BASE, "finding": finding}}
        args = {"project_id": 7, "start_sha": BASE, "issue_key": "TASK-10", "review": [result],
                "commit_message": "fix(TASK-10): wait for the list", "actions": actions}
        self.assertEqual(prepare(args), {"actions": actions, "commit_message": args["commit_message"]})
        extra = CommitTests.exact_edit("extra", revision=None)
        self.assertEqual(prepare({**args, "actions": [*actions, extra]}),
                         {"actions": [*actions, extra], "commit_message": args["commit_message"]})
        created = {
            "action": "create",
            "file_path": "server/native/web/quick-actions.dom.test.tsx",
            "content": "import test from 'node:test'\n",
        }
        manifest = CommitTests.exact_edit("server/package.json", revision=None)
        self.assertEqual(prepare({**args, "actions": [*actions, manifest, created]}),
                         {"actions": [*actions, manifest, created], "commit_message": args["commit_message"]})
        reordered = [*actions[1:4], actions[0], actions[4], extra]
        self.assertEqual(prepare({**args, "actions": reordered})["actions"],
                         [actions[0], actions[4], *actions[1:4], extra])
        self.assertEqual(prepare({**args, "actions": [extra, *actions]})["actions"],
                         [actions[0], actions[4], *actions[1:4], extra])
        with self.assertRaises(ConnectorError) as missing_error:
            prepare({**args, "actions": actions[:3]})
        self.assertEqual(missing_error.exception.code, "repair_scope_mismatch")
        self.assertIn(paths[3], str(missing_error.exception))
        for changes in (
            {"start_sha": COMMIT}, {"review": [{**result, "state": "succeeded"}]},
            {"review": [{**result, "error_code": "timeout"}]}, {"review": [result, result]},
            {"issue_key": "TASK-1"}, {"actions": actions[:3]}, {"branch": "main"},
            {"actions": [{"action": "update", "file_path": paths[0], "content": "full", "last_commit_id": BASE},
                         *actions[1:]]},
            {"actions": [*actions, {**created, "content": None}]},
            {"actions": [*actions, {**created, "last_commit_id": BASE}]},
            {"actions": [*actions, {"action": "delete", "file_path": "extra"}]},
            {"actions": [CommitTests.exact_edit(path) for path in
                         [*paths, *(f"extra-{index}" for index in range(COMMIT_FILES - len(paths) + 1))]]},
        ):
            with self.subTest(fields=changes.keys()), self.assertRaises(ConnectorError):
                prepare({**args, **changes})
        for path in (".gitlab-ci.yml", ".gitlab/jobs.yml", "sub/.gitlab-ci.yml", "sub/.gitlab-ci.yaml"):
            with self.assertRaises(ConnectorError):
                prepare({**args, "actions": [*actions, CommitTests.exact_edit(path, revision=None)]})
            with self.assertRaises(ConnectorError):
                prepare({**args, "actions": [*actions, {**created, "file_path": path}]})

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
            {"action": "update", "file_path": "docs/entry.md", "content": "full"},
            {"action": "delete", "file_path": "docs/entry.md"},
        ])
        exact = CommitTests.exact_edit("docs/entry.md")
        omitted = {key: value for key, value in exact.items() if key != "last_commit_id"}
        other = CommitTests.exact_edit("docs/entry.md", anchor="other")
        full = {"action": "update", "file_path": "docs/entry.md", "last_commit_id": BASE, "content": "full"}
        invalid.extend({**body, "actions": actions} for actions in (
            [exact, exact], [exact, {**other, "last_commit_id": "c" * 40}], [exact, full], [full, exact],
            [omitted, other], [omitted, omitted],
        ))
        self.assertIsNone(CreateCommit.model_validate(
            {**body, "actions": [omitted]},
        ).actions[0].last_commit_id)
        invalid.extend({**body, "actions": [value]} for value in [
            {**action, "replace_exact": exact["replace_exact"]},
            {**exact, "content": "not the same content source"},
            {**exact, "replace_exact": {"anchor": "", "replacement": "new"}},
            {**exact, "replace_exact": {"anchor": "same", "replacement": "same"}},
        ])
        invalid.append({**body, "actions": [{**action, "content": "x" * 200001}]})
        invalid.append({**body, "actions": [{**exact, "replace_exact": {"anchor": "old", "replacement": "x" * 200001}}]})
        self.assertEqual(len(CreateCommit.model_validate(
            {**body, "actions": [CommitTests.exact_edit(f"src/file-{i}.ts", anchor=f"old-{i}") for i in range(25)]},
        ).actions), 25)
        invalid.append({**body, "actions": [{**action, "file_path": str(i)} for i in range(COMMIT_FILES + 1)]})
        invalid.append({**body, "actions": [CommitTests.exact_edit("one", anchor=str(i)) for i in range(COMMIT_EDITS + 1)]})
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
