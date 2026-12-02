"""YouTrack article creation: exact project scope, consent, readback and before-image."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from app.connector_errors import ConnectorError
from app.youtrack_tools import YouTrack, fingerprint

INSTANCE = "11111111-1111-1111-1111-111111111111"


async def adapter_call(adapter, name, arguments):
    """Invoke one YouTrack adapter for the single instance these cases admit."""
    return await adapter.call(name, arguments, instance_id=INSTANCE)

TOKEN = "synthetic-youtrack-article-token"


def article(project="0-1", summary="Title", content="Body", identity="10-2", updated=10):
    return {"id": identity, "idReadable": "ABC-A-2", "project": {"id": project},
            "summary": summary, "content": content, "updated": updated}


class Transport:
    def __init__(self):
        self.calls = []
        self.payloads = []
        self.article_state = article()
        self.project_page = {"id": "0-1", "name": "P"}
        self.fail_post = False
        self.fail_read = False

    def __call__(self, request):
        path = request.url.path.removeprefix("/api/")
        self.calls.append((request.method, path))
        payload = json.loads(request.content) if request.content else {}
        if path == "admin/projects/0-1":
            return httpx.Response(200, json=self.project_page)
        if path == "articles" and request.method == "POST":
            self.payloads.append(payload)
            self.article_state = {**self.article_state, **payload, "updated": 11}
            return httpx.Response(503 if self.fail_post else 200, json=self.article_state)
        if path in {"articles/10-2", "articles/ABC-A-2"} and request.method == "GET":
            if self.fail_read:
                return httpx.Response(503)
            return httpx.Response(200, json=self.article_state)
        raise AssertionError(f"Unexpected synthetic YouTrack path {request.method} {path}")


class Lifecycle:
    def __init__(self):
        self.calls = []

    async def prepare(self, before, desired):
        self.calls.append(("prepare", before, desired))

    async def acknowledge(self, value):
        self.calls.append(("acknowledge", value))

    async def observe(self, outcome, basis, value):
        self.calls.append(("observe", outcome, basis, value))


class ArticleCreateTests(unittest.IsolatedAsyncioTestCase):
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
            credentials = {"base_url": "https://youtrack.example.test", "token": TOKEN,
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
        return YouTrack(connectors), credentials

    async def test_create_posts_the_exact_project_and_reads_the_article_back(self):
        adapter, _ = self.adapter()
        lifecycle = Lifecycle()
        adapter.lifecycle = lifecycle
        result = await adapter_call(adapter, "youtrack_article_create",
                                    {"project": "0-1", "summary": "Title", "content": "Body"})
        self.assertTrue(result["created"])
        self.assertEqual(result["article"]["id"], "10-2")
        self.assertEqual(result["article"]["project"], {"id": "0-1"})
        self.assertEqual(result["article"]["summary"], "Title")
        self.assertEqual(result["article"]["content"], "Body")
        self.assertEqual(result["before_image"], fingerprint(result["article"]))
        self.assertEqual(self.transport.payloads,
                         [{"project": {"id": "0-1"}, "summary": "Title", "content": "Body"}])
        self.assertEqual(self.transport.calls,
                         [("GET", "admin/projects/0-1"), ("POST", "articles"),
                          ("GET", "articles/10-2")])
        self.assertEqual(lifecycle.calls[0],
                         ("prepare", None, {"project": {"id": "0-1"}, "summary": "Title", "content": "Body"}))
        self.assertEqual(lifecycle.calls[1][0], "acknowledge")
        self.assertEqual(lifecycle.calls[2][0:2], ("observe", "confirmed"))
        self.assertNotIn(TOKEN, str(result))

    async def test_exact_project_grant_creates_an_article_in_that_project(self):
        adapter, _ = self.adapter(finite=True)
        result = await adapter_call(adapter, "youtrack_article_create",
                                    {"project": "0-1", "summary": "Title", "content": "Body"})
        self.assertTrue(result["created"])
        self.assertEqual(self.transport.calls, [("POST", "articles"), ("GET", "articles/10-2")])

    async def test_create_refuses_a_project_outside_the_exact_grant_before_io(self):
        adapter, _ = self.adapter(finite=True)
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "youtrack_article_create",
                               {"project": "0-2", "summary": "Title", "content": "Body"})
        self.assertEqual(caught.exception.code, "project_out_of_scope")
        self.assertEqual(self.transport.calls, [])

    async def test_create_refuses_a_project_the_token_does_not_resolve(self):
        self.transport.project_page = {"id": "0-2", "name": "Other"}
        adapter, _ = self.adapter()
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "youtrack_article_create",
                               {"project": "0-1", "summary": "Title", "content": "Body"})
        self.assertEqual(caught.exception.code, "project_out_of_scope")
        self.assertEqual(self.transport.calls, [("GET", "admin/projects/0-1")])

    async def test_account_wide_scope_without_write_consent_sends_nothing(self):
        adapter, _ = self.adapter(write=False)
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "youtrack_article_create",
                               {"project": "0-1", "summary": "Title", "content": "Body"})
        self.assertEqual(caught.exception.code, "access_denied")
        self.assertEqual(self.transport.calls, [])

    async def test_read_only_policy_sends_nothing(self):
        adapter, _ = self.adapter(allowed=False)
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "youtrack_article_create",
                               {"project": "0-1", "summary": "Title", "content": "Body"})
        self.assertEqual(caught.exception.code, "access_denied")
        self.assertEqual(self.transport.calls, [])

    async def test_credential_material_is_never_written(self):
        adapter, _ = self.adapter()
        for field in ("summary", "content"):
            with self.subTest(field=field):
                arguments = {"project": "0-1", "summary": "Title", "content": "Body"}
                arguments[field] = f"leak {TOKEN}"
                with self.assertRaises(ConnectorError) as caught:
                    await adapter_call(adapter, "youtrack_article_create", arguments)
                self.assertEqual(caught.exception.code, "unsafe_edit_projection")
        self.assertEqual(self.transport.calls, [("GET", "admin/projects/0-1")] * 2)
        self.assertEqual(self.transport.payloads, [])

    async def test_uncertain_post_is_not_retried_and_the_article_reads_back(self):
        self.transport.fail_post = True
        adapter, _ = self.adapter()
        lifecycle = Lifecycle()
        adapter.lifecycle = lifecycle
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "youtrack_article_create",
                               {"project": "0-1", "summary": "Title", "content": "Body"})
        self.assertEqual(caught.exception.code, "outcome_unknown")
        self.assertEqual(self.transport.calls,
                         [("GET", "admin/projects/0-1"), ("POST", "articles")])
        self.assertIn(("observe", "unknown", "insufficient_evidence", None), lifecycle.calls)
        read = await adapter_call(adapter, "youtrack_article_read", {"article_id": "10-2"})
        self.assertEqual(read["article"]["summary"], "Title")
        self.assertEqual(read["article"]["content"], "Body")

    async def test_failed_readback_is_unknown_and_never_repeats_the_post(self):
        self.transport.fail_read = True
        adapter, _ = self.adapter()
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "youtrack_article_create",
                               {"project": "0-1", "summary": "Title", "content": "Body"})
        self.assertEqual(caught.exception.code, "outcome_unknown")
        self.assertEqual(self.transport.calls,
                         [("GET", "admin/projects/0-1"), ("POST", "articles"),
                          ("GET", "articles/10-2")])
        self.transport.fail_read = False
        read = await adapter_call(adapter, "youtrack_article_read", {"article_id": "10-2"})
        self.assertEqual(read["article"]["id"], "10-2")

    async def test_reconcile_confirms_a_created_article_by_acknowledged_id(self):
        adapter, credentials = self.adapter()
        outcome, basis, observed = await adapter.reconcile(
            {"path": "articles", "before": None,
             "desired": {"project": {"id": "0-1"}, "summary": "Title", "content": "Body"}},
            {"id": "10-2"}, credentials=credentials)
        self.assertEqual((outcome, basis), ("confirmed", "current_state"))
        self.assertEqual(observed["id"], "10-2")
        self.assertEqual(self.transport.calls, [("GET", "articles/10-2")])
