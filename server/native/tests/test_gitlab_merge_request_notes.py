"""Typed mechanical read for GitLab merge request notes."""

import unittest

from app.connector_errors import ConnectorError
from app.integrations.gitlab import READS, TOOLS, GitLab

INSTANCE = "11111111-1111-4111-8111-111111111111"
TOKEN = "glpat-synthetic-token"


class ConnectorsStub:
    async def credentials(self, instance_id):
        assert instance_id == INSTANCE
        return {
            "base_url": "https://gitlab.example.test",
            "token": TOKEN,
            "account_scope": "full",
            "username": "bot",
            "user_id": 42,
        }


class MergeRequestNotesTests(unittest.IsolatedAsyncioTestCase):
    def test_operation_is_registered_as_mechanical_read(self):
        descriptor = TOOLS["gitlab_merge_request_notes"]
        self.assertFalse(descriptor.write)
        self.assertIs(descriptor.remote_inference, False)
        self.assertIn("gitlab_merge_request_notes", READS)

    async def test_reads_notes_with_projection_and_pagination(self):
        seen = []

        async def request(method, path, *, credentials, params=None, json=None, raw=False):
            seen.append((method, path, dict(params or {})))
            return [
                {
                    "id": 101,
                    "body": "Review <!-- marker:abc -->",
                    "noteable_iid": 129,
                    "noteable_type": "MergeRequest",
                    "system": False,
                    "created_at": "2026-12-20T10:00:00Z",
                    "updated_at": "2026-12-20T10:00:00Z",
                    "author": {"id": 7, "username": "reviewer", "name": "Rev", "state": "active"},
                    "resolvable": True,
                    "resolved": False,
                    "extra_secret": "ignored",
                },
            ], "2"

        adapter = GitLab(ConnectorsStub())
        adapter.request = request
        result = await adapter.call(
            "gitlab_merge_request_notes",
            {"project_id": "5", "iid": 129, "per_page": 20},
            instance_id=INSTANCE,
        )
        self.assertEqual(seen, [
            ("GET", "/projects/5/merge_requests/129/notes",
             {"sort": "desc", "order_by": "created_at", "page": 1, "per_page": 20}),
        ])
        self.assertEqual(result["items"], [{
            "id": 101,
            "body": "Review <!-- marker:abc -->",
            "noteable_iid": 129,
            "noteable_type": "MergeRequest",
            "system": False,
            "created_at": "2026-12-20T10:00:00Z",
            "updated_at": "2026-12-20T10:00:00Z",
            "author": {"id": 7, "username": "reviewer", "name": "Rev"},
            "resolvable": True,
            "resolved": False,
        }])
        self.assertEqual(result["next_arguments"], {
            "project_id": "5", "iid": 129, "page": 2, "per_page": 20,
            "sort": "desc", "order_by": "created_at",
        })
        self.assertTrue(result["coverage"]["has_more"])

    async def test_rejects_note_from_other_merge_request(self):
        async def request(method, path, *, credentials, params=None, json=None, raw=False):
            return [{
                "id": 102, "body": "Wrong MR", "noteable_iid": 999, "noteable_type": "MergeRequest",
            }], None

        adapter = GitLab(ConnectorsStub())
        adapter.request = request
        with self.assertRaises(ConnectorError):
            await adapter.call(
                "gitlab_merge_request_notes",
                {"project_id": "5", "iid": 129},
                instance_id=INSTANCE,
            )


if __name__ == "__main__":
    unittest.main()
