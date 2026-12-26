"""Workspace materialization for terminal commit actions."""

import hashlib
import unittest

from app.integrations.gitlab import (
    MATERIALIZED_COMMIT_BYTES,
    MATERIALIZED_FILE_BYTES,
    CreateCommit,
)

from taskonaut.integrations.workspace_commit import (
    MAX_WORKSPACE_COMMIT_BYTES,
    WorkspaceCommitLimit,
    resolve_workspace_commit,
)


class WorkspaceCommitTests(unittest.IsolatedAsyncioTestCase):
    async def test_resolves_each_workspace_path_once(self):
        request = CreateCommit.model_validate({
            "project_id": "77",
            "start_sha": "a" * 40,
            "commit_message": "Repair CI",
            "actions": [
                {"action": "create", "file_path": "new.py", "workspace_path": "src/new.py"},
                {"action": "update", "file_path": "main.py", "workspace_path": "src/main.py",
                 "last_commit_id": "b" * 40},
            ],
        })
        reads = []

        async def read(path):
            reads.append(path)
            return f"content of {path}\n".encode()

        resolved = await resolve_workspace_commit(request, read)
        self.assertEqual(reads, ["src/new.py", "src/main.py"])
        self.assertEqual(resolved["actions"], [
            {"action": "create", "file_path": "new.py", "content": "content of src/new.py\n"},
            {"action": "update", "file_path": "main.py", "content": "content of src/main.py\n",
             "last_commit_id": "b" * 40},
        ])
        self.assertNotIn("workspace_path", resolved["actions"][0])

    async def test_accepts_large_workspace_file_up_to_the_materialized_limit(self):
        body = "k" * (250 * 1024)
        request = CreateCommit.model_validate({
            "project_id": "77", "start_sha": "a" * 40, "commit_message": "Publish large file",
            "actions": [{"action": "create", "file_path": "large.txt", "workspace_path": "large.txt"}],
        })

        async def read(path):
            return body.encode()

        resolved = await resolve_workspace_commit(request, read)
        self.assertEqual(resolved["actions"][0]["content"], body)
        self.assertNotIn("workspace_path", resolved["actions"][0])
        self.assertTrue(resolved["host_materialized"])
        CreateCommit.model_validate(resolved)

        # Inline model content keeps the smaller wire cap.
        with self.assertRaises(ValueError):
            CreateCommit.model_validate({
                "project_id": "77", "start_sha": "a" * 40, "commit_message": "Publish large file",
                "actions": [{"action": "create", "file_path": "large.txt", "content": body}],
            })

    async def test_rejects_non_utf8_and_oversized_files(self):
        request = CreateCommit.model_validate({
            "project_id": "77", "start_sha": "a" * 40, "commit_message": "Repair CI",
            "actions": [{"action": "create", "file_path": "new.py", "workspace_path": "src/new.py"}],
        })

        async def binary(path):
            return b"\xff\xfe"

        with self.assertRaisesRegex(ValueError, "UTF-8"):
            await resolve_workspace_commit(request, binary)

        async def oversized(path):
            return b"x" * (MAX_WORKSPACE_COMMIT_BYTES + 1)

        with self.assertRaisesRegex(ValueError, "bounded content") as caught:
            await resolve_workspace_commit(request, oversized)
        self.assertEqual(caught.exception.code, "commit_file_size_limit")
        self.assertEqual(MAX_WORKSPACE_COMMIT_BYTES, MATERIALIZED_FILE_BYTES)

    async def test_rejects_workspace_commit_over_the_materialized_commit_limit(self):
        request = CreateCommit.model_validate({
            "project_id": "77", "start_sha": "a" * 40, "commit_message": "Repair CI",
            "actions": [
                {"action": "create", "file_path": f"part{index}.txt", "workspace_path": f"part{index}.txt"}
                for index in range(3)
            ],
        })

        async def read(path):
            return b"x" * MATERIALIZED_FILE_BYTES

        with self.assertRaises(WorkspaceCommitLimit) as caught:
            await resolve_workspace_commit(request, read)
        self.assertEqual(caught.exception.code, "commit_size_limit")
        self.assertGreater(MATERIALIZED_COMMIT_BYTES, MATERIALIZED_FILE_BYTES)
        self.assertEqual(caught.exception.detail["workspace_path"], "part2.txt")

    async def test_preserves_verified_range_actions_beside_workspace_files(self):
        before = "one\r\ntwo\r\n"
        range_action = {
            "action": "update", "file_path": "docs/note.md",
            "replace_exact": {
                "start_line": 1, "end_line": 1,
                "range_sha256": hashlib.sha256(b"one\r\n").hexdigest(),
                "file_sha256": hashlib.sha256(before.encode()).hexdigest(),
                "replacement": "ONE\r\n",
            },
        }
        request = CreateCommit.model_validate({
            "project_id": "77", "start_sha": "a" * 40, "commit_message": "Publish notes",
            "actions": [
                {"action": "create", "file_path": "new.txt", "workspace_path": "new.txt"},
                range_action,
            ],
        })

        async def read(path):
            self.assertEqual(path, "new.txt")
            return b"new file\n"

        resolved = await resolve_workspace_commit(request, read)
        self.assertEqual(resolved["actions"][1], range_action)
        self.assertTrue(resolved["host_materialized"])
        CreateCommit.model_validate(resolved)

        range_only = CreateCommit.model_validate({
            "project_id": "77", "start_sha": "a" * 40, "commit_message": "Update notes",
            "actions": [range_action],
        })

        async def unexpected(path):
            raise AssertionError(f"Range action must not read the workspace: {path}")

        resolved = await resolve_workspace_commit(range_only, unexpected)
        self.assertEqual(resolved["actions"], [range_action])

    async def test_requires_exactly_one_content_source(self):
        with self.assertRaises(ValueError):
            CreateCommit.model_validate({
                "project_id": "77", "start_sha": "a" * 40, "commit_message": "Repair CI",
                "actions": [{"action": "create", "file_path": "new.py",
                             "content": "text", "workspace_path": "src/new.py"}],
            })
        with self.assertRaises(ValueError):
            CreateCommit.model_validate({
                "project_id": "77", "start_sha": "a" * 40, "commit_message": "Repair CI",
                "actions": [{"action": "delete", "file_path": "new.py", "workspace_path": "src/new.py",
                             "last_commit_id": "b" * 40}],
            })
