"""Verify the documented API paths, page identities and continuations without provider I/O."""

import base64
import secrets
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from app.connector_errors import ConnectorError
from app.knowledge_pages import TEXT_WINDOW, BookStack, Confluence
from pydantic import ValidationError


class KnowledgePageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.secret = secrets.token_urlsafe(27)
        self.config = {"base_url": "https://docs.example.test/library", "account_scope": "full",
                       "token": f"reader:{self.secret}"}
        self.connectors = SimpleNamespace(credentials=AsyncMock(return_value=self.config))
        self.requests = []
        self.responses = []

        def respond(request):
            self.assertEqual((request.method, request.url.host), ("GET", "docs.example.test"))
            self.requests.append(request)
            return httpx.Response(200, json=self.responses.pop(0))

        client = httpx.AsyncClient
        transport = httpx.MockTransport(respond)
        self.enterContext(patch("app.service_reads.httpx.AsyncClient",
                                side_effect=lambda **kw: client(transport=transport, **kw)))

    async def test_bookstack_search_uses_type_filter_and_page_numbers(self):
        service = BookStack(self.connectors)
        self.responses = [
            {"data": [], "total": 0},
            {"data": [{"type": "page", "name": "First", "id": 13, "url": "untrusted"}], "total": 2},
            {"data": [{"type": "page", "name": "Second", "id": 45}], "total": 2},
        ]
        await service.verify(self.config)
        result = await service.call("bookstack_search", {"query": "release", "limit": 1}, instance_id="books")
        self.assertEqual(result["items"], [{"id": "13", "title": "First"}])
        more = await service.call("bookstack_search", result["next_arguments"], instance_id="books")
        self.assertIsNone(more["next_arguments"])
        self.assertEqual(more["items"][0]["id"], "45")
        req = self.requests[-1]
        self.assertEqual(req.url.path, "/library/api/search")
        self.assertEqual(dict(req.url.params), {"page": "2", "count": "1", "query": "release {type:page}"})
        self.assertTrue(req.headers["Authorization"] == f"Token {self.config['token']}")

    async def test_bookstack_reads_the_same_text_revision_or_stops(self):
        service = BookStack(self.connectors)
        text = "А" * TEXT_WINDOW + " & next"
        page = {"id": 9, "name": "Notes", "html": f"<p>{text.replace('&', '&amp;')}</p><script>hidden</script>"}
        self.responses = [page, page, {**page, "html": "<p>Other text</p>"}]
        first = await service.call("bookstack_page", {"page_id": "9"}, instance_id="books")
        self.assertEqual(self.requests[0].url.path, "/library/api/pages/9")
        self.assertTrue(first["truncated"])
        self.assertEqual(len(first["text"]), TEXT_WINDOW)
        last = await service.call("bookstack_page", first["next_arguments"], instance_id="books")
        self.assertIsNone(last["next_arguments"])
        self.assertEqual(first["text"] + last["text"], text)
        with self.assertRaises(ConnectorError) as changed:
            await service.call("bookstack_page", first["next_arguments"], instance_id="books")
        self.assertEqual(changed.exception.code, "source_changed")

    async def test_cloud_uses_cql_cursor_and_v2_storage_body(self):
        self.config.update(base_url="https://docs.example.test/wiki", token=f"reader@example.test:{self.secret}")
        service = Confluence(self.connectors)
        self.responses = [
            {"results": [{"type": "page", "id": "87", "title": "Release notes"}],
             "_links": {"next": "https://other.example.test/ignored?cursor=c%2B1%3D&limit=1"}},
            {"results": [], "_links": {}},
            {"id": "87", "title": "Release notes", "status": "current",
             "body": {"storage": {"value": "<h1>Title</h1><p>Read <b>this</b>.</p>"}}},
        ]
        first = await service.call("confluence_search", {"query": "тест"}, instance_id="cloud")
        self.assertEqual(first["items"], [{"id": "87", "title": "Release notes"}])
        last = await service.call("confluence_search", first["next_arguments"], instance_id="cloud")
        self.assertIsNone(last["next_arguments"])
        result = await service.call("confluence_page", {"page_id": "87"}, instance_id="cloud")
        self.assertEqual(result["text"], "Title\n\nRead this.")
        expected = "Basic " + base64.b64encode(self.config["token"].encode()).decode()
        self.assertTrue(all(req.headers["Authorization"] == expected for req in self.requests))
        search, follow, page = self.requests
        self.assertEqual(search.url.path, "/wiki/rest/api/content/search")
        self.assertEqual(follow.url.path, search.url.path)
        self.assertEqual(dict(follow.url.params), {"cursor": "c+1=", "limit": "20", "cql": 'type = page AND text ~ "тест"'})
        self.assertEqual(page.url.path, "/wiki/api/v2/pages/87")
        self.assertEqual(page.url.params["body-format"], "storage")

    async def test_data_center_uses_offset_and_content_api(self):
        self.config["token"] = self.secret
        service = Confluence(self.connectors)
        page = {"id": "101", "type": "page", "title": "Manual", "status": "current"}
        self.responses = [
            {"results": [page], "_links": {"next": "/rest/api/content/search?start=1"}},
            {"results": []},
            {**page, "body": {"storage": {"value": "<p>Manual</p>"}}},
            {**page, "type": "blogpost", "body": {"storage": {"value": "Not a page"}}},
        ]
        result = await service.call("confluence_search", {"limit": 1}, instance_id="dc")
        await service.call("confluence_search", result["next_arguments"], instance_id="dc")
        self.assertEqual(self.requests[-1].url.params["start"], "1")
        read = await service.call("confluence_page", {"page_id": "101"}, instance_id="dc")
        self.assertEqual(read["text"], "Manual")
        req = self.requests[-1]
        self.assertTrue(req.headers["Authorization"] == f"Bearer {self.secret}")
        self.assertEqual(req.url.path, "/library/rest/api/content/101")
        self.assertEqual(req.url.params["expand"], "body.storage")
        with self.assertRaises(ConnectorError):
            await service.call("confluence_page", {"page_id": "101"}, instance_id="dc")

    async def test_refuse_invalid_requests_before_transport(self):
        with self.assertRaises(ConnectorError):
            await Confluence(self.connectors).verify(self.config)
        service = BookStack(self.connectors)
        for args in ({"page_id": "../search"}, {"page_id": "1", "offset": 1}, {"page_id": "2", "url": "/"}):
            with self.assertRaises(ValidationError):
                await service.call("bookstack_page", args, instance_id="books")
        with self.assertRaises(ConnectorError):
            await service.call("bookstack_search", {"query": "{type:book}"}, instance_id="books")
        self.assertFalse(self.requests)

    async def test_malformed_success_foreign_id_or_echoed_secret_never_becomes_page_text(self):
        service = BookStack(self.connectors)
        page = {"id": 1, "name": "Manual", "html": "A" * (TEXT_WINDOW - 1) + self.secret}
        for reply in ({}, {"id": 1, "name": "Manual"}, {**page, "id": 2, "html": "Other"}, page):
            self.responses.append(reply)
            with self.assertRaises(ConnectorError) as caught:
                await service.call("bookstack_page", {"page_id": "1"}, instance_id="books")
            self.assertEqual(caught.exception.code, "invalid_response")
        for reply in ({}, {"results": []}, {"data": [{"type": "chapter", "id": 4}], "total": 1}):
            self.responses.append(reply)
            with self.assertRaises(ConnectorError):
                await service.verify(self.config)
