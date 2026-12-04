"""The gateway catalog boundary reads only safe public model aliases."""

import asyncio
import json
import unittest
from unittest.mock import patch

import httpx
from pydantic import SecretStr

from taskonaut.gateway_catalog import GatewayCatalogError, fetch_gateway_models

BASE = "https://gateway.test/v1"
KEY = SecretStr("sk-virtual")


def catalog(*identifiers):
    return {"object": "list", "data": [{"id": identifier} for identifier in identifiers]}


class GatewayCatalogTests(unittest.IsolatedAsyncioTestCase):
    def serve(self, handler):
        calls = []
        options = []

        def record(request):
            calls.append(request)
            return handler(request)

        client = httpx.AsyncClient

        def factory(**kwargs):
            options.append(kwargs)
            return client(transport=httpx.MockTransport(record), **kwargs)

        return patch("taskonaut.gateway_catalog.httpx.AsyncClient", side_effect=factory), calls, options

    async def test_reads_deduplicated_public_aliases_from_the_model_endpoint(self):
        patcher, calls, options = self.serve(lambda request: httpx.Response(
            200, json=catalog("terra", "terra", "sol"),
        ))
        with patcher:
            models = await fetch_gateway_models(BASE, KEY)
        self.assertEqual(models, ("terra", "sol"))
        request, = calls
        self.assertEqual((request.method, str(request.url)), ("GET", "https://gateway.test/v1/models"))
        self.assertEqual(request.headers["authorization"], "Bearer sk-virtual")
        self.assertEqual(request.headers["accept-encoding"], "identity")
        self.assertIs(options[0]["follow_redirects"], False)
        self.assertLessEqual(options[0]["timeout"].read, 15)

    async def test_loopback_http_test_endpoint_is_accepted(self):
        patcher, calls, _ = self.serve(lambda request: httpx.Response(200, json=catalog("terra")))
        with patcher:
            models = await fetch_gateway_models("http://127.0.0.1:4000", KEY)
        self.assertEqual(models, ("terra",))
        self.assertEqual(str(calls[0].url), "http://127.0.0.1:4000/models")

    async def test_redirect_is_not_followed(self):
        patcher, calls, _ = self.serve(lambda request: httpx.Response(
            302, headers={"Location": "https://elsewhere.test/models"},
        ))
        with patcher, self.assertRaises(GatewayCatalogError):
            await fetch_gateway_models(BASE, KEY)
        self.assertEqual(len(calls), 1)

    async def test_error_status_and_body_never_reach_the_caller(self):
        patcher, _, _ = self.serve(lambda request: httpx.Response(
            500, text="sk-virtual upstream-secret error body",
        ))
        with patcher, self.assertRaises(GatewayCatalogError) as raised:
            await fetch_gateway_models(BASE, KEY)
        message = str(raised.exception)
        for secret in ("sk-virtual", "upstream-secret", "error body"):
            self.assertNotIn(secret, message)

    async def test_refused_catalog_reports_an_installation_friendly_error(self):
        patcher, _, _ = self.serve(lambda request: httpx.Response(401))
        with patcher, self.assertRaises(GatewayCatalogError) as raised:
            await fetch_gateway_models(BASE, KEY)
        self.assertIn("refused", str(raised.exception))

    async def test_oversized_catalog_is_rejected(self):
        patcher, _, _ = self.serve(lambda request: httpx.Response(
            200, json=catalog(*(f"model-{index}" for index in range(20))),
        ))
        with patcher, self.assertRaises(GatewayCatalogError) as raised:
            await fetch_gateway_models(BASE, KEY, max_bytes=64)
        self.assertIn("size", str(raised.exception))

    async def test_excess_model_count_is_rejected(self):
        patcher, _, _ = self.serve(lambda request: httpx.Response(200, json=catalog("a", "b", "c")))
        with patcher, self.assertRaises(GatewayCatalogError) as raised:
            await fetch_gateway_models(BASE, KEY, max_models=2)
        self.assertIn("more models", str(raised.exception))

    async def test_catalog_cannot_advertise_the_installation_key(self):
        patcher, _, _ = self.serve(lambda request: httpx.Response(200, json=catalog(f"model-{KEY.get_secret_value()}")))
        with patcher, self.assertRaises(GatewayCatalogError) as raised:
            await fetch_gateway_models(BASE, KEY)
        self.assertNotIn(KEY.get_secret_value(), str(raised.exception))

    async def test_catalog_size_limit_does_not_depend_on_upstream_compression(self):
        import gzip

        payload = gzip.compress(json.dumps(catalog("writer")).encode())
        patcher, _, _ = self.serve(lambda request: httpx.Response(
            200, headers={"Content-Encoding": "gzip"}, content=payload,
        ))
        with patcher, self.assertRaisesRegex(GatewayCatalogError, "uncompressed"):
            await fetch_gateway_models(BASE, KEY)

    async def test_invalid_public_identifiers_are_rejected(self):
        for entry in ({"id": "bad id"}, {"id": "bad\nid"}, {"id": ""}, {"id": 7}, {"object": "list"}, "terra"):
            with self.subTest(entry=entry):
                patcher, _, _ = self.serve(lambda request, entry=entry: httpx.Response(
                    200, json={"data": [entry]},
                ))
                with patcher, self.assertRaises(GatewayCatalogError):
                    await fetch_gateway_models(BASE, KEY)

    async def test_non_openai_payloads_are_rejected(self):
        for payload in (b"not json", json.dumps({"data": {}}).encode(), json.dumps([]).encode()):
            with self.subTest(payload=payload):
                patcher, _, _ = self.serve(lambda request, payload=payload: httpx.Response(200, content=payload))
                with patcher, self.assertRaises(GatewayCatalogError):
                    await fetch_gateway_models(BASE, KEY)

    async def test_unsafe_base_and_missing_key_make_no_request(self):
        for base in (
            "http://gateway.test", "https://user:pass@gateway.test", "https://gateway.test?models=1",
            "https://gateway.test#models", "file:///etc/passwd", "https://gateway.test:0",
        ):
            with self.subTest(base=base):
                patcher, calls, _ = self.serve(lambda request: httpx.Response(200, json=catalog("terra")))
                with patcher, self.assertRaises(GatewayCatalogError):
                    await fetch_gateway_models(base, KEY)
                self.assertEqual(calls, [])
        patcher, calls, _ = self.serve(lambda request: httpx.Response(200, json=catalog("terra")))
        with patcher, self.assertRaises(GatewayCatalogError):
            await fetch_gateway_models(BASE, SecretStr(""))
        self.assertEqual(calls, [])

    async def test_slow_gateway_is_bounded(self):
        async def stall(request):
            await asyncio.sleep(5)
            return httpx.Response(200, json=catalog("terra"))

        patcher, _, _ = self.serve(stall)
        with patcher, self.assertRaises(GatewayCatalogError) as raised:
            await fetch_gateway_models(BASE, KEY, timeout_seconds=0.05)
        self.assertIn("in time", str(raised.exception))
