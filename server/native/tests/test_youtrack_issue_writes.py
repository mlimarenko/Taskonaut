"""YouTrack issue writes: exact project scope, explicit consent and readback."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from app.connector_errors import ConnectorError
from app.youtrack_tools import YouTrack

INSTANCE = "11111111-1111-1111-1111-111111111111"


async def adapter_call(adapter, name, arguments):
    """Invoke one YouTrack adapter for the single instance these cases admit."""
    return await adapter.call(name, arguments, instance_id=INSTANCE)

TOKEN = "synthetic-youtrack-token"


def issue(project="0-1", summary="Summary", description="Body", identity="9-9"):
    return {"id": identity, "idReadable": "ABC-1", "project": {"id": project},
            "summary": summary, "description": description, "updated": 10, "commentsCount": 0}


class Transport:
    def __init__(self):
        self.calls = []
        self.issue_state = issue()
        self.comment_state = None
        self.project_page = {"id": "0-1", "name": "P"}

    def __call__(self, request):
        path = request.url.path.removeprefix("/api/")
        self.calls.append((request.method, path))
        payload = json.loads(request.content) if request.content else {}
        if path == "admin/projects/0-1":
            return httpx.Response(200, json=self.project_page)
        if path == "issues" and request.method == "POST":
            self.issue_state = {**self.issue_state, "summary": payload["summary"],
                                "project": payload["project"]}
            if "description" in payload:
                self.issue_state["description"] = payload["description"]
            return httpx.Response(200, json=self.issue_state)
        if path in {"issues/ABC-1", "issues/9-9"} and request.method == "GET":
            return httpx.Response(200, json=self.issue_state)
        if path == "issues/9-9" and request.method == "POST":
            self.issue_state = {**self.issue_state, **payload}
            return httpx.Response(200, json=self.issue_state)
        if path == "issues/9-9/comments" and request.method == "POST":
            self.comment_state = {"id": "c-1", "text": payload["text"]}
            return httpx.Response(200, json=self.comment_state)
        if path == "issues/9-9/comments/c-1":
            return httpx.Response(200, json=self.comment_state)
        raise AssertionError(f"Unexpected synthetic YouTrack path {request.method} {path}")


class IssueWriteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.transport = Transport()
        self.original = httpx.AsyncClient
        patcher = patch("app.youtrack_tools.httpx.AsyncClient",
                        side_effect=lambda **kw: self.original(
                            transport=httpx.MockTransport(self.transport), **kw))
        patcher.start()
        self.addCleanup(patcher.stop)

    def adapter(self, *, write=True, allowed=True, finite=False):
        if finite:
            credentials: dict[str, object] = {"base_url": "https://youtrack.example.test", "token": TOKEN,
                                              "project_ids": ["0-1"]}
        else:
            credentials = {"base_url": "https://youtrack.example.test", "token": TOKEN,
                           "account_scope": "full"}
            if write:
                credentials["write"] = True
        connectors = SimpleNamespace(credentials=AsyncMock(return_value=credentials),
                                     instance=lambda _: {"generation": 1},
                                     allowed=lambda *_args, **_kwargs: allowed,
                                     guard=lambda *_args, **_kwargs: None)
        return YouTrack(connectors)

    async def test_create_uses_the_exact_project_and_reads_it_back(self):
        adapter = self.adapter()
        result = await adapter_call(adapter, "youtrack_issue_create", {"project": "0-1", "summary": "New task"})
        self.assertTrue(result["created"])
        self.assertEqual(result["issue"]["project"], {"id": "0-1"})
        self.assertEqual(result["issue"]["summary"], "New task")
        self.assertEqual(self.transport.calls,
                         [("GET", "admin/projects/0-1"), ("POST", "issues"), ("GET", "issues/9-9")])
        self.assertNotIn(TOKEN, str(result))

    async def test_create_refuses_a_project_the_token_does_not_resolve(self):
        self.transport.project_page = {"id": "0-2", "name": "Other"}
        adapter = self.adapter()
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "youtrack_issue_create", {"project": "0-1", "summary": "New task"})
        self.assertEqual(caught.exception.code, "project_out_of_scope")
        self.assertEqual(self.transport.calls, [("GET", "admin/projects/0-1")])

    async def test_broad_scope_without_write_consent_sends_nothing(self):
        adapter = self.adapter(write=False)
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "youtrack_issue_create", {"project": "0-1", "summary": "New task"})
        self.assertEqual(caught.exception.code, "access_denied")
        self.assertEqual(self.transport.calls, [])

    async def test_finite_scope_write_sends_nothing(self):
        adapter = self.adapter(finite=True)
        for operation, arguments in (
            ("youtrack_issue_create", {"project": "0-1", "summary": "New task"}),
            ("youtrack_issue_update", {"issue_id": "ABC-1", "summary": "Revised"}),
            ("youtrack_issue_comment", {"issue_id": "ABC-1", "text": "Comment"}),
        ):
            with self.subTest(operation=operation):
                with self.assertRaises(ConnectorError) as caught:
                    await adapter_call(adapter, operation, arguments)
                self.assertEqual(caught.exception.code, "access_denied")
        self.assertEqual(self.transport.calls, [])

    async def test_read_only_policy_sends_nothing(self):
        adapter = self.adapter(allowed=False)
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "youtrack_issue_comment", {"issue_id": "ABC-1", "text": "Hello"})
        self.assertEqual(caught.exception.code, "access_denied")
        self.assertEqual(self.transport.calls, [])

    async def test_update_reads_the_issue_and_confirms_the_supplied_field(self):
        self.transport.issue_state = issue(summary="Old summary")
        adapter = self.adapter()
        result = await adapter_call(adapter, "youtrack_issue_update", {"issue_id": "ABC-1", "summary": "New summary"})
        self.assertEqual(result["issue"]["summary"], "New summary")
        self.assertEqual(self.transport.calls,
                         [("GET", "issues/ABC-1"), ("POST", "issues/9-9"), ("GET", "issues/9-9")])

    async def test_comment_reads_the_issue_and_the_exact_comment(self):
        adapter = self.adapter()
        result = await adapter_call(adapter, "youtrack_issue_comment", {"issue_id": "ABC-1", "text": "Hello"})
        self.assertEqual(result["comment"]["id"], "c-1")
        self.assertEqual(result["comment"]["text"], "Hello")
        self.assertEqual(self.transport.calls,
                         [("GET", "issues/ABC-1"), ("POST", "issues/9-9/comments"),
                          ("GET", "issues/9-9/comments/c-1")])

    async def test_credential_material_is_never_written(self):
        adapter = self.adapter()
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "youtrack_issue_create",
                               {"project": "0-1", "summary": f"leak {TOKEN}"})
        self.assertEqual(caught.exception.code, "unsafe_edit_projection")
        self.assertEqual(self.transport.calls, [("GET", "admin/projects/0-1")])
