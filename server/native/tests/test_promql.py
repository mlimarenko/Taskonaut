"""Both metrics providers use the enrolled tenant and the same bounded PromQL contract."""

import base64
import secrets
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from app.connector_errors import ConnectorError
from app.promql import Prometheus, VictoriaMetrics
from app.service_reads import MAX_RESPONSE_BYTES
from pydantic import ValidationError


class PromQLTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.secret = secrets.token_urlsafe(24)
        self.config = {"base_url": "https://metrics.example.test/select/23/prometheus/",
                       "account_scope": "full", "token": self.secret}
        self.connectors = SimpleNamespace(credentials=AsyncMock(return_value=self.config))
        self.requests = []
        self.response = httpx.Response(200, json={
            "status": "success", "data": {"resultType": "vector", "result": [{"metric": {}, "value": [10, "1"]}]},
        })

        def respond(request):
            self.requests.append(request)
            if isinstance(self.response, Exception):
                raise self.response
            return self.response

        client = httpx.AsyncClient
        transport = httpx.MockTransport(respond)
        self.enterContext(patch("app.service_reads.httpx.AsyncClient",
                                side_effect=lambda **kw: client(transport=transport, **kw)))

    async def test_probe_and_limited_instant_query(self):
        adapter = VictoriaMetrics(self.connectors)
        await adapter.verify(self.config)
        self.assertEqual(self.requests[0].url.params["query"], "vector(1)")
        self.response = httpx.Response(200, json={
            "status": "success", "isPartial": True, "data": {"resultType": "vector", "result": [
                {"metric": {"job": "web"}, "value": [10, "5"]},
                {"metric": {"job": "worker"}, "value": [10, "6"]},
            ]},
        })
        expression = 'sum by(job) (up{env="test"})'
        result = await adapter.call("victoriametrics_query", {"query": expression, "time": 10, "limit": 1},
                                    instance_id="metrics-23")
        self.connectors.credentials.assert_awaited_once_with("metrics-23")
        request = self.requests[-1]
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.url.path, "/select/23/prometheus/api/v1/query")
        self.assertEqual(request.url.params["query"], expression)
        self.assertEqual(request.url.params["time"], "10")
        self.assertTrue(request.headers["Authorization"] == f"Bearer {self.secret}")
        self.assertTrue(result["partial"] and result["truncated"])
        self.assertEqual(result["result"], [{"metric": {"job": "web"}, "value": [10, "5"]}])

    async def test_native_histograms_share_the_point_limit_with_float_samples(self):
        adapter = Prometheus(self.connectors)
        for field in ("metric", "vector"):
            self.config["token"] = f"reader:{field}"
            await adapter.verify(self.config)
        histogram = [10, {"count": "3", "sum": "1.5", "buckets": [[1, "0", "1", "3"]]}]
        for kind, fields in (("vector", {"histogram": histogram}),
                             ("matrix", {"values": [[20, "1"]], "histograms": [histogram]})):
            row = {"metric": {}, **fields}
            self.response = httpx.Response(200, json={
                "status": "success", "data": {"resultType": kind, "result": [row]},
            })
            result = await adapter.call("prometheus_query", {"query": "duration"}, instance_id="metrics")
            self.assertEqual(result["result"], [row])

    async def test_provider_controlled_names_and_samples_cannot_echo_credentials(self):
        adapter = Prometheus(self.connectors)
        for row in (
            {"metric": {self.secret: "label"}, "value": [10, "1"]},
            {"metric": {}, "value": [10, self.secret]},
            {"metric": {}, "histogram": [10, {"count": self.secret, "sum": "1"}]},
        ):
            self.response = httpx.Response(200, json={
                "status": "success", "data": {"resultType": "vector", "result": [row]},
            })
            with self.assertRaises(ConnectorError):
                await adapter.verify(self.config)

    async def test_range_query_and_basic_auth(self):
        self.config["token"] = f"reader:{self.secret}"
        values = [{"metric": {"job": "web"}, "values": [[10, "2"], [20, "3"]]}]
        self.response = httpx.Response(200, json={
            "status": "success", "data": {"resultType": "matrix", "result": values},
        })
        result = await Prometheus(self.connectors).call(
            "prometheus_query_range", {"query": "up", "start": 10, "end": 20, "step": 10}, instance_id="first",
        )
        request, = self.requests
        self.assertEqual(request.url.path, "/select/23/prometheus/api/v1/query_range")
        self.assertTrue(request.headers["Authorization"] == "Basic " + base64.b64encode(
            self.config["token"].encode()).decode())
        self.assertEqual(result["result"], values)
        self.assertFalse(result["partial"] or result["truncated"])

    async def test_invalid_queries_and_scope_never_reach_the_provider(self):
        adapter = Prometheus(self.connectors)
        for overrides in ({"step": 0}, {"start": 11}, {"end": 360}, {"limit": 51}, {"query": " "},
                          {"end": 604801, "step": 3600},
                          {"url": "https://other.example.test"}, {"method": "POST"}, {"end": True}):
            with self.assertRaises(ValidationError):
                await adapter.call("prometheus_query_range", {
                    "query": "up", "start": 0, "end": 10, "step": 1, **overrides,
                }, instance_id="first")
        with self.assertRaises(ConnectorError):
            await adapter.call("victoriametrics_query", {"query": "up"}, instance_id="first")
        for overrides in ({"write": True}, {"account_scope": None}, {"base_url": "http://example.test"},
                          {"base_url": "https://example.test/api/v1"}, {"base_url": "https://example.test/x/../y"},
                          {"base_url": "https://example.test/%2e"}, {"project_ids": ["one"]}, {"token": "reader:"}):
            with self.assertRaises(ConnectorError):
                await adapter.verify({**self.config, **overrides})
        self.assertEqual(self.requests, [])

    async def test_timeout_and_unexpected_encoding_do_not_yield_data(self):
        adapter = Prometheus(self.connectors)
        self.response = httpx.ReadTimeout("timeout")
        with self.assertRaises(ConnectorError) as timeout:
            await adapter.verify(self.config)
        self.assertEqual(timeout.exception.code, "response_unavailable")
        self.response = httpx.Response(200, headers={"Content-Encoding": "unsupported"}, content=b"{}")
        with self.assertRaises(ConnectorError) as error:
            await adapter.verify(self.config)
        self.assertEqual(error.exception.code, "invalid_response")

    async def test_refusals_do_not_disclose_the_response_or_follow_redirects(self):
        adapter = Prometheus(self.connectors)
        for index, response in enumerate((
            httpx.Response(302, headers={"Location": "https://other.example.test"}),
            httpx.Response(401, text=self.secret),
            httpx.Response(200, json={"status": "error", "error": self.secret}),
            httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": [{}]}}),
            httpx.Response(200, json={"status": "success", "data": {
                "resultType": "vector", "result": [{"metric": {"job": self.secret}, "value": [10, "1"]}],
            }}),
            httpx.Response(200, content=b" " * (MAX_RESPONSE_BYTES + 1)),
        ), 1):
            self.response = response
            with self.assertRaises(ConnectorError) as caught:
                await adapter.verify(self.config)
            self.assertNotIn(self.secret, str(caught.exception))
            self.assertEqual(len(self.requests), index)
