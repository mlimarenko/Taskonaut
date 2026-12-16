"""The finalize check reports the runner source that new work actually uses."""

import hashlib
import json
import tempfile
import unittest
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import httpx

from taskonaut import deployment_checks
from taskonaut.deployment_config import InstallationError
from taskonaut.runner_contracts import PreparedRunnerSlot, RunnerBinding, RunnerScope


class _Connection:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def execute(self, statement):
        return None


class _Store:
    def __init__(self, settings, security):
        self.values = {}

    async def put(self, data):
        digest = hashlib.sha256(data).hexdigest()
        self.values[digest] = data
        return digest

    async def get(self, digest):
        return self.values[digest]


def binding():
    return RunnerBinding(
        runner_id="operator",
        scope=RunnerScope(actor_id="operator", workspace_key="a" * 64),
        image="registry/runner@sha256:" + "b" * 64,
        source_sha="c" * 40,
        storage_id="operator-store",
        helpers_sha256="d" * 64,
        shell_url="https://shell.operator.internal",
        desktop_url="https://desktop.operator.internal",
    )


def slot():
    return PreparedRunnerSlot(
        runner_id="runner-1",
        image="registry/runner@sha256:" + "b" * 64,
        source_sha="c" * 40,
        storage_id="capacity-store",
        helpers_sha256="d" * 64,
        shell_url="https://shell.capacity.internal",
        projects_id="capacity-projects",
        downloads_id="capacity-downloads",
        home_id="capacity-home",
        journal_id="capacity-journal",
    )


def saved_bindings():
    return json.dumps([binding().model_dump(mode="json")])


def prepared_capacity():
    return json.dumps([slot().model_dump(mode="json")])


# Runner checks exercise the runner source; the gateway GET has its own tests below.
SYNTHETIC_CATALOG = ("terra-model",)


@contextmanager
def boundaries(get):
    with (
        patch.object(deployment_checks.psycopg.AsyncConnection, "connect",
                     new=AsyncMock(return_value=_Connection())),
        patch.object(deployment_checks, "ObjectStore", _Store),
        patch.object(deployment_checks, "temporal", new=AsyncMock(return_value=object())),
        patch("taskonaut.runner_control.RunnerControl.get", new=get),
    ):
        yield


class RunnerCheckTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="deployment-check-")
        self.addCleanup(directory.cleanup)
        self.directory = directory

    def values(self, **runner):
        return {
            "TASKONAUT_PRODUCT_MODE": "standalone",
            "DATA_DIR": self.directory.name,
            "ENCRYPTION_KEY": "deployment-check-key-000000000000",
            "TASKONAUT_DATABASE_URL": "postgresql://taskonaut@127.0.0.1/taskonaut",
            "TASKONAUT_MODEL": "terra",
            "TASKONAUT_MODEL_ROUTES": json.dumps([
                {"alias": "terra", "model": "terra-model", "transport": "litellm"},
            ]),
            "LITELLM_API_BASE": "https://gateway.test/v1",
            "LITELLM_API_KEY": "sk-virtual",
            **runner,
        }

    async def test_capacity_source_never_probes_saved_bindings(self):
        get = AsyncMock(side_effect=OSError("the retained operator runner is not running"))
        with boundaries(get):
            report = await deployment_checks.check(self.values(
                TASKONAUT_RUNNER_BINDINGS=saved_bindings(),
                TASKONAUT_RUNNER_CAPACITY=prepared_capacity(),
            ), catalog=SYNTHETIC_CATALOG)
        self.assertEqual(report["runner"], "capacity_configured")
        get.assert_not_awaited()

    async def test_saved_binding_is_the_only_source_without_capacity(self):
        get = AsyncMock(return_value=object())
        with boundaries(get):
            report = await deployment_checks.check(self.values(
                TASKONAUT_RUNNER_BINDINGS=saved_bindings(),
            ), catalog=SYNTHETIC_CATALOG)
        self.assertEqual(report["runner"], "verified")
        self.assertEqual(
            [(call.args, call.kwargs["mode"]) for call in get.await_args_list],
            [((binding().workspace_id,), "shell"), ((binding().workspace_id,), "desktop")],
        )

    async def test_unavailable_saved_binding_still_fails_the_check(self):
        get = AsyncMock(side_effect=OSError("connection refused"))
        with boundaries(get), self.assertRaises(InstallationError) as raised:
            await deployment_checks.check(
                self.values(TASKONAUT_RUNNER_BINDINGS=saved_bindings()), catalog=SYNTHETIC_CATALOG,
            )
        self.assertIn("runner", str(raised.exception))

    async def test_capacity_without_saved_bindings_stays_configured(self):
        get = AsyncMock()
        with boundaries(get):
            report = await deployment_checks.check(self.values(
                TASKONAUT_RUNNER_CAPACITY=prepared_capacity(),
            ), catalog=SYNTHETIC_CATALOG)
        self.assertEqual(report["runner"], "capacity_configured")
        get.assert_not_awaited()

    async def test_no_runner_source_stays_unassigned(self):
        get = AsyncMock()
        with boundaries(get):
            report = await deployment_checks.check(self.values(), catalog=SYNTHETIC_CATALOG)
        self.assertEqual(report["runner"], "unassigned")
        get.assert_not_awaited()

    def gateway_values(self):
        return self.values()

    def gateway_catalog(self, payload):
        calls = []

        def respond(request):
            calls.append((request.method, str(request.url), request.headers["authorization"]))
            return httpx.Response(200, json=payload)

        client = httpx.AsyncClient
        return (
            calls,
            patch("taskonaut.gateway_catalog.httpx.AsyncClient",
                  side_effect=lambda **kw: client(transport=httpx.MockTransport(respond), **kw)),
        )

    async def test_gateway_transport_reads_the_public_catalog(self):
        calls, catalog = self.gateway_catalog({"data": [{"id": "terra-model"}]})
        with boundaries(AsyncMock()), catalog:
            report = await deployment_checks.check(self.gateway_values())
        self.assertEqual(report["gateway"], "model_listed")
        self.assertEqual(calls, [("GET", "https://gateway.test/v1/models", "Bearer sk-virtual")])

    async def test_missing_gateway_model_fails_the_check(self):
        calls, catalog = self.gateway_catalog({"data": [{"id": "another-model"}]})
        with boundaries(AsyncMock()), catalog, self.assertRaises(InstallationError) as raised:
            await deployment_checks.check(self.gateway_values())
        self.assertIn("not available", str(raised.exception))
        self.assertEqual(len(calls), 1)
        self.assertNotIn("sk-virtual", str(raised.exception))

    def included_values(self):
        return {
            **self.values(),
            "TASKONAUT_MODEL": "primary",
            "LITELLM_API_KEY": "paid-key",
            "LITELLM_INCLUDED_API_KEY": "included-key",
            "TASKONAUT_MODEL_ROUTES": json.dumps([
                {"alias": "primary", "model": "metered-model", "transport": "litellm"},
                {
                    "alias": "bonus", "model": "vendor/model", "transport": "litellm",
                    "included_only": True, "supported_efforts": ["high"],
                    "native_window": {
                        "model": "vendor/model", "input_tokens": 200000, "output_tokens": 16000,
                    },
                },
            ]),
        }

    async def test_included_catalog_uses_its_own_credential_and_strict_binding(self):
        calls = []

        def respond(request):
            calls.append(request.headers["authorization"])
            model = "vendor/model" if request.headers["authorization"] == "Bearer included-key" else "metered-model"
            return httpx.Response(200, json={"data": [{"id": model}]})

        client = httpx.AsyncClient
        values = self.included_values()
        with (
            boundaries(AsyncMock()),
            patch("taskonaut.gateway_catalog.httpx.AsyncClient",
                  side_effect=lambda **kw: client(transport=httpx.MockTransport(respond), **kw)),
        ):
            report = await deployment_checks.check(values)
        self.assertEqual(report["gateway"], "model_listed")
        self.assertEqual(calls, ["Bearer paid-key", "Bearer included-key"])
        configured = deployment_checks.settings(values)
        configured.provision_models(("metered-model",), included_ids=("vendor/model",))
        self.assertEqual(configured.models, ["primary", "bonus"])

    async def test_missing_included_model_fails_its_catalog_binding(self):
        calls = []

        def respond(request):
            calls.append(request.headers["authorization"])
            model = "other-model" if request.headers["authorization"] == "Bearer included-key" else "metered-model"
            return httpx.Response(200, json={"data": [{"id": model}]})

        client = httpx.AsyncClient
        with (
            boundaries(AsyncMock()),
            patch("taskonaut.gateway_catalog.httpx.AsyncClient",
                  side_effect=lambda **kw: client(transport=httpx.MockTransport(respond), **kw)),
            self.assertRaisesRegex(InstallationError, "not listed by its gateway credential") as raised,
        ):
            await deployment_checks.check(self.included_values())
        self.assertEqual(calls, ["Bearer paid-key", "Bearer included-key"])
        self.assertNotIn("included-key", str(raised.exception))
