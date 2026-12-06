"""Workspace materialization for terminal commit actions."""

import unittest

from app.gitlab import CreateCommit

from taskonaut.workspace_commit import MAX_WORKSPACE_COMMIT_BYTES, resolve_workspace_commit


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

        with self.assertRaisesRegex(ValueError, "bounded content"):
            await resolve_workspace_commit(request, oversized)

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
