"""Provider observations do not invent terminal or stable coverage."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from app.connector_errors import ConnectorError
from app.integrations.gitlab import MAX_RESPONSE_BYTES, GitLab
from app.integrations.youtrack import YouTrack

INSTANCE = "88888888-8888-4888-8888-888888888888"


async def adapter_call(adapter, name, arguments):
    """Invoke one connector adapter for the single instance these cases admit."""
    return await adapter.call(name, arguments, instance_id=INSTANCE)


class ProviderObservationTests(unittest.IsolatedAsyncioTestCase):
    async def test_gitlab_commit_history_is_finite_and_paged(self):
        credentials = {"base_url": "https://git.example.test", "token": "synthetic-token", "account_scope": "full"}
        adapter = GitLab(SimpleNamespace(credentials=AsyncMock(return_value=credentials)))
        original = httpx.AsyncClient
        calls = []

        def respond(request):
            calls.append(request)
            return httpx.Response(200, json=[{"id": "a" * 40}], headers={"x-next-page": "2"})

        transport = httpx.MockTransport(respond)
        with patch("app.integrations.gitlab.httpx.AsyncClient", side_effect=lambda **kw: original(transport=transport, **kw)):
            result = await adapter_call(adapter, "gitlab_repository_commits", {"project_id": "12", "ref": "a" * 40})
        self.assertEqual(calls[0].url.path, "/api/v4/projects/12/repository/commits")
        self.assertEqual(calls[0].url.params["ref_name"], "a" * 40)
        self.assertEqual(result["next_arguments"]["page"], 2)
        self.assertTrue(result["coverage"]["has_more"])

    async def test_gitlab_response_ceiling_refuses_oversized_body(self):
        credentials = {"base_url": "https://git.example.test", "token": "synthetic-token", "account_scope": "full"}
        adapter = GitLab(SimpleNamespace(credentials=AsyncMock(return_value=credentials)))
        original = httpx.AsyncClient
        transport = httpx.MockTransport(lambda request: httpx.Response(200, content=b"x" * (MAX_RESPONSE_BYTES + 1)))
        with (patch("app.integrations.gitlab.httpx.AsyncClient", side_effect=lambda **kw: original(transport=transport, **kw)),
              self.assertRaises(ConnectorError)):
            await adapter_call(adapter, "gitlab_projects", {})

    async def test_gitlab_project_pagination_header(self):
        credentials = {"base_url": "https://git.example.test", "token": "synthetic-token", "account_scope": "full"}
        original = httpx.AsyncClient
        for header, has_more, complete in ((None, None, False), ("", False, True), ("2", True, False)):
            with self.subTest(header=header):
                adapter = GitLab(SimpleNamespace(credentials=AsyncMock(return_value=credentials)))
                self.addAsyncCleanup(adapter.close)
                headers = {} if header is None else {"x-next-page": header}
                transport = httpx.MockTransport(lambda request, headers=headers: httpx.Response(200, json=[], headers=headers))
                with patch("app.integrations.gitlab.httpx.AsyncClient", side_effect=lambda transport=transport, **kw: original(transport=transport, **kw)):
                    result = await adapter_call(adapter, "gitlab_projects", {})
                self.assertIs(result["coverage"]["has_more"], has_more)
                self.assertEqual(result["coverage"]["complete"], complete)
                self.assertEqual(result["next_arguments"] is not None, has_more is True)

    async def test_youtrack_issue_updated_drift_is_not_complete(self):
        credentials = {"base_url": "https://youtrack.example.test", "token": "synthetic-token",
                       "project_ids": ["0-1"]}
        connectors = SimpleNamespace(credentials=AsyncMock(return_value=credentials),
                                     instance=lambda _: {"generation": 1},
                                     allowed=lambda *_args, **_kwargs: True,
                                     guard=lambda *_args, **_kwargs: None)
        adapter = YouTrack(connectors)
        original = httpx.AsyncClient
        for later, complete in ((42, True), (43, False)):
            with self.subTest(later=later):
                calls = []

                def respond(request, calls=calls, later=later):
                    calls.append(request.url.path)
                    if request.url.path.endswith("/comments"):
                        return httpx.Response(200, json=[])
                    updated = 42 if len(calls) == 1 else later
                    return httpx.Response(200, json={"id": "1-2", "idReadable": "ABC-2",
                        "project": {"id": "0-1"}, "summary": "Issue", "description": "Body",
                        "updated": updated})

                transport = httpx.MockTransport(respond)
                with patch("app.integrations.youtrack.httpx.AsyncClient", side_effect=lambda transport=transport, **kw: original(transport=transport, **kw)):
                    result = await adapter_call(adapter, "youtrack_issue_read", {"issue_id": "ABC-2"})
                self.assertEqual(result["complete"], complete)
                self.assertEqual(result["source_changed"], not complete)
                self.assertEqual(len(calls), 3)
