"""The finalize check reports the runner source that new work actually uses."""

import hashlib
import json
import tempfile
import unittest
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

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
                {"alias": "terra", "model": "terra-model", "transport": "openai_subscription", "account": "fixture"},
            ]),
            **runner,
        }

    async def test_capacity_source_never_probes_saved_bindings(self):
        get = AsyncMock(side_effect=OSError("the retained operator runner is not running"))
        with boundaries(get):
            report = await deployment_checks.check(self.values(
                TASKONAUT_RUNNER_BINDINGS=saved_bindings(),
                TASKONAUT_RUNNER_CAPACITY=prepared_capacity(),
            ))
        self.assertEqual(report["runner"], "capacity_configured")
        get.assert_not_awaited()

    async def test_saved_binding_is_the_only_source_without_capacity(self):
        get = AsyncMock(return_value=object())
        with boundaries(get):
            report = await deployment_checks.check(self.values(
                TASKONAUT_RUNNER_BINDINGS=saved_bindings(),
            ))
        self.assertEqual(report["runner"], "verified")
        self.assertEqual(
            [(call.args, call.kwargs["mode"]) for call in get.await_args_list],
            [((binding().workspace_id,), "shell"), ((binding().workspace_id,), "desktop")],
        )

    async def test_unavailable_saved_binding_still_fails_the_check(self):
        get = AsyncMock(side_effect=OSError("connection refused"))
        with boundaries(get), self.assertRaises(InstallationError) as raised:
            await deployment_checks.check(self.values(TASKONAUT_RUNNER_BINDINGS=saved_bindings()))
        self.assertIn("runner", str(raised.exception))

    async def test_capacity_without_saved_bindings_stays_configured(self):
        get = AsyncMock()
        with boundaries(get):
            report = await deployment_checks.check(self.values(
                TASKONAUT_RUNNER_CAPACITY=prepared_capacity(),
            ))
        self.assertEqual(report["runner"], "capacity_configured")
        get.assert_not_awaited()

    async def test_no_runner_source_stays_unassigned(self):
        get = AsyncMock()
        with boundaries(get):
            report = await deployment_checks.check(self.values())
        self.assertEqual(report["runner"], "unassigned")
        get.assert_not_awaited()
