"""YouTrack articles: scoped reads, edit receipts and guarded creation."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from app.connector_errors import ConnectorError
from app.integrations.youtrack import YouTrack, fingerprint, source_capture
from pydantic import ValidationError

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


class ArticleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.transport = Transport()
        self.original = httpx.AsyncClient
        patcher = patch("app.integrations.youtrack.httpx.AsyncClient",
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

    async def test_range_returns_only_requested_lines_without_an_edit_receipt(self):
        self.transport.article_state = article(content="Outside first\nSecond\n\nFourth\nOutside last")
        self.transport.article_state["created"] = 5
        adapter, _ = self.adapter(write=False)
        result = await adapter_call(adapter, "youtrack_article_read",
                                    {"article_id": "ABC-A-2", "start_line": 2, "end_line": 4})
        self.assertEqual(self.transport.calls, [("GET", "articles/ABC-A-2")])
        self.assertEqual(result["article"]["content"], "Second\n\nFourth")
        self.assertEqual(result["article"]["idReadable"], "ABC-A-2")
        self.assertEqual(result["article"]["updated"], 10)
        self.assertEqual(result["article"]["created"], 5)
        self.assertFalse(result["complete"])
        self.assertFalse(result["editable"])
        self.assertNotIn("before_image", result)
        _, metadata = source_capture("youtrack_article_read", result)
        self.assertEqual(metadata["source_revision"], "10")
        self.assertEqual(metadata["source_completeness"], "partial")
        self.assertEqual(metadata["source_coordinates"], {
            "url": "https://youtrack.example.test/articles/ABC-A-2",
            "start_line": 2, "end_line": 4, "total_lines": 5,
        })

    async def test_an_explicit_range_is_never_an_edit_receipt_even_if_it_spans_the_article(self):
        adapter, _ = self.adapter()
        for line, expected in (("Second", "Second"), (TOKEN, "[REDACTED]")):
            with self.subTest(redacted=line == TOKEN):
                self.transport.article_state = article(content=f"Visible\n{line}")
                result = await adapter_call(adapter, "youtrack_article_read",
                                            {"article_id": "10-2", "start_line": 1, "end_line": 2})
                self.assertEqual(result["content_total_lines"], 2)
                self.assertEqual(result["article"]["content"], f"Visible\n{expected}")
                self.assertFalse(result["complete"])
                self.assertNotIn("before_image", result)

    async def test_range_cannot_go_past_the_last_line_or_read_non_text(self):
        adapter, _ = self.adapter()
        for content in ("First\nSecond", None, ""):
            with self.subTest(content=content):
                self.transport.article_state = article(content=content)
                with self.assertRaises(ConnectorError) as caught:
                    await adapter_call(adapter, "youtrack_article_read",
                                       {"article_id": "10-2", "start_line": 1, "end_line": 3})
                self.assertEqual(caught.exception.code, "article_lines_unavailable")
        self.assertEqual(self.transport.calls, [("GET", "articles/10-2")] * 3)

    async def test_invalid_ranges_and_ranged_write_arguments_send_nothing(self):
        adapter, _ = self.adapter()
        for args in ({"start_line": 1}, {"end_line": 3}, {"start_line": 2, "end_line": 1},
                     {"start_line": True, "end_line": 1}, {"start_line": 1, "end_line": 201},
                     {"start_line": None}, {"end_line": None}, {"start_line": None, "end_line": None},
                     {"start_line": 1, "end_line": None}):
            with self.subTest(args=args), self.assertRaises(ValidationError):
                await adapter_call(adapter, "youtrack_article_read", {"article_id": "10-2", **args})
        with self.assertRaises(ValidationError):
            await adapter_call(adapter, "youtrack_article_update", {
                "article_id": "10-2", "summary": "Title", "content": "Body",
                "before_image": "1" * 64, "start_line": 1, "end_line": 1,
            })
        self.assertEqual(self.transport.calls, [])

    async def test_full_article_still_supplies_the_before_image(self):
        adapter, _ = self.adapter()
        original = fingerprint(self.transport.article_state)
        self.transport.article_state["created"] = 5
        result = await adapter_call(adapter, "youtrack_article_read", {"article_id": "10-2"})
        self.assertEqual(result["article"]["created"], 5)
        self.assertEqual(result["before_image"], original)
        self.assertEqual(set(result), {"article", "before_image", "editable", "complete"})
        self.assertTrue(result["editable"])
        self.assertTrue(result["complete"])
        self.assertEqual(result["before_image"], fingerprint(result["article"]))

    async def test_invalid_creation_time_is_not_inferred(self):
        adapter, _ = self.adapter(write=False)
        for value in (None, True, "5"):
            self.transport.article_state["created"] = value
            result = await adapter_call(adapter, "youtrack_article_read", {"article_id": "10-2"})
            self.assertNotIn("created", result["article"])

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
