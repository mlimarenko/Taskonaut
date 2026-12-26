"""Project discovery returns bounded identities and an explicit continuation."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.integrations.gitlab import ConnectorError, GitLab
from app.integrations.accounts import GitLabConnection

INSTANCE = "77777777-7777-4777-8777-777777777777"


async def adapter_call(adapter, name, arguments):
    """Invoke one GitLab adapter for the single instance these cases admit."""
    return await adapter.call(name, arguments, instance_id=INSTANCE)


def service():
    connectors = SimpleNamespace(
        credentials=AsyncMock(return_value=GitLabConnection("https://gitlab.example", "token")),
    )
    return GitLab(connectors)


class ProjectDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_names_resolve_within_the_connected_account(self):
        subject = service()
        calls = []

        async def request(method, path, *, credentials, params=None, json=None, raw=False):
            calls.append((method, path, params))
            return [
                {"id": 49, "name": "Harness", "path_with_namespace": "piping-space/infrastructure/harness",
                 "web_url": "https://gitlab.example/piping-space/infrastructure/harness", "secret": "drop"},
            ], "2"

        subject.request = request
        result = await adapter_call(subject, "gitlab_projects", {"search": "harness", "page": 1})
        self.assertEqual(calls, [("GET", "/projects", {
            "membership": "true", "simple": "true", "order_by": "path", "sort": "asc",
            "page": 1, "per_page": 50, "search": "harness",
        })])
        self.assertEqual(result["projects"], [{
            "id": 49, "name": "Harness", "path_with_namespace": "piping-space/infrastructure/harness",
            "web_url": "https://gitlab.example/piping-space/infrastructure/harness",
        }])
        self.assertEqual(result["next_arguments"]["page"], 2)
        self.assertFalse(result["coverage"]["complete"])

    async def test_last_page_is_complete(self):
        subject = service()

        async def request(method, path, *, credentials, params=None, json=None, raw=False):
            return [{"id": 1, "path_with_namespace": "group/project"}], ""

        subject.request = request
        result = await adapter_call(subject, "gitlab_projects", {})
        self.assertIsNone(result["next_arguments"])
        self.assertTrue(result["coverage"]["complete"])

    async def test_invalid_identity_fails_closed(self):
        subject = service()

        async def request(method, path, *, credentials, params=None, json=None, raw=False):
            return [{"id": "49", "path_with_namespace": "group/project"}], None

        subject.request = request
        with self.assertRaisesRegex(ConnectorError, "invalid project identity"):
            await adapter_call(subject, "gitlab_projects", {})
