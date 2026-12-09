"""IronRAG streamable-HTTP transport hands MCP bodies to the client unbuffered."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx2

from app.connector_errors import ConnectorError
from app.ironrag import MAX_RESPONSE_BYTES, IronRAG

CREDENTIALS = {
    "base_url": "https://ironrag.example.test",
    "api_key": "synthetic-key",
    "library_refs": ["team/docs"],
}


class _Chunks(httpx2.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk

    async def aclose(self):
        self.closed = True


class _Client:
    def __init__(self, response):
        self.response = response
        self.closed = False
        self.requests = []

    def build_request(self, method, url, **kwargs):
        request = SimpleNamespace(method=method, url=url, **kwargs)
        self.requests.append(request)
        return request

    async def send(self, request, stream=True):
        return self.response

    async def aclose(self):
        self.closed = True


class IronRAGStreamingTests(unittest.IsolatedAsyncioTestCase):
    async def test_mcp_response_is_streamed_and_bounded_on_read(self):
        stream = _Chunks([b"event: message\n", b"data: {}\n\n"])
        upstream = httpx2.Response(200, stream=stream)
        client = _Client(upstream)
        adapter = IronRAG(SimpleNamespace())

        with patch("app.ironrag.httpx2.AsyncClient", return_value=client):
            response = await adapter.request(
                "POST", "/v1/mcp", credentials=CREDENTIALS, content=b"{}",
            )

            self.assertEqual(response.status_code, 200)
            self.assertFalse(response.is_stream_consumed)
            self.assertEqual([chunk async for chunk in response.aiter_bytes()],
                             [b"event: message\n", b"data: {}\n\n"])
            self.assertTrue(stream.closed)
            await response.aclose()

        self.assertTrue(client.closed)

    async def test_mcp_stream_stops_at_the_source_ceiling(self):
        stream = _Chunks([b"x" * (MAX_RESPONSE_BYTES + 1)])
        upstream = httpx2.Response(200, stream=stream)
        client = _Client(upstream)
        adapter = IronRAG(SimpleNamespace())

        with patch("app.ironrag.httpx2.AsyncClient", return_value=client):
            response = await adapter.request(
                "POST", "/v1/mcp", credentials=CREDENTIALS, content=b"{}",
            )
            with self.assertRaises(ConnectorError) as error:
                async for _ in response.aiter_bytes():
                    pass
            self.assertEqual(error.exception.code, "response_too_large")
            await response.aclose()

        self.assertTrue(stream.closed)
        self.assertTrue(client.closed)

    async def test_rejected_mcp_response_closes_the_client(self):
        upstream = httpx2.Response(403, json={"error": "denied"})
        client = _Client(upstream)
        adapter = IronRAG(SimpleNamespace())

        with patch("app.ironrag.httpx2.AsyncClient", return_value=client):
            with self.assertRaises(ConnectorError) as error:
                await adapter.request(
                    "POST", "/v1/mcp", credentials=CREDENTIALS, content=b"{}",
                )
            self.assertEqual(error.exception.code, "provider_rejected")

        self.assertTrue(client.closed)
