"""Fleet-admission observation keeps fail-closed fences with fewer round trips.

The repeated observation batches both optional existence probes into one
round trip and verifies ownership exactly where the pooled transaction or the
owner session can observe it. Classification of missing/partial schema, role,
ownership and drain state must not change.
"""

import asyncio
import os
import unittest
from contextlib import contextmanager
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from app.database import DatabaseBusyError, DatabaseError

from taskonaut import product_lifecycle
from taskonaut.fleet_admission import FleetAdmission
from taskonaut.fleet_registry import PROTOCOL, FleetAdmissionError, FleetRegistry
from taskonaut.product_lifecycle import ProductRoleLifecycle
from taskonaut.worker_adoption import PROTOCOL as ADOPTION_PROTOCOL
from taskonaut.worker_adoption import AdoptionBinding, WorkerAdoption

BUILD_SHA = "a" * 40
CLUSTER_POLICY = "b" * 64
ROLE_POLICY = "c" * 64
SOURCE_SCHEMA = "taskonaut_app"
NATIVE_SCHEMA = "taskonaut_native"
QUEUE = "queue-1"
FLEET_ENV = {
    "TASKONAUT_FLEET_REGISTRY_SCHEMA", "TASKONAUT_FLEET_REQUIRED", "TASKONAUT_RELEASE_GENERATION",
    "RENDER_SERVICE_ID", "RENDER_SERVICE_NAME", "RENDER_INSTANCE_ID", "RENDER_GIT_COMMIT",
    "TASKONAUT_LOCAL_FLEET_SERVICE_ID", "TASKONAUT_LOCAL_FLEET_INSTANCE_ID", "TASKONAUT_LOCAL_FLEET_SERVICE_NAME",
}
IDENTITY = {
    "protocol": "taskonaut-role-drain-v1", "instance": "d" * 32, "process_pid": 4242,
    "build": BUILD_SHA, "schema": SOURCE_SCHEMA, "role": "worker", "owner_pid": 4242,
    "owner_started": "2026-12-01T00:00:00+00:00", "cluster_policy": CLUSTER_POLICY,
    "role_policy": ROLE_POLICY,
}
FLEET_ROW = ("fleet-1", SOURCE_SCHEMA, NATIVE_SCHEMA, QUEUE, True)


@contextmanager
def clean_env(**overrides):
    env = {key: value for key, value in os.environ.items() if key not in FLEET_ENV}
    env.update(overrides)
    with patch.dict(os.environ, env, clear=True):
        yield


class FakeCursor:
    def __init__(self, rows):
        self.rows = list(rows)

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def fetchall(self):
        rows, self.rows = self.rows, []
        return rows


class RegistryStub:
    """Answers registry statements from a canned admission state."""

    def __init__(self, *, registry=True, protocol=PROTOCOL, fleet=None, roles=(),
                 adoption_installed=False, adoption_row=None):
        self.registry = registry
        self.protocol = protocol
        self.fleet = fleet
        self.roles = list(roles)
        self.adoption_installed = adoption_installed
        self.adoption_row = adoption_row
        self.calls: list[tuple[str, tuple]] = []

    def execute(self, statement, params=()):
        text = statement.as_bytes(None).decode() if hasattr(statement, "as_bytes") else str(statement)
        text = " ".join(text.split())
        self.calls.append((text, tuple(params)))
        if text == "SELECT to_regclass(%s), to_regclass(%s)":
            return FakeCursor([(1 if self.registry else None, 2 if self.adoption_installed else None)])
        if text == "SELECT to_regclass(%s)":
            installed = self.registry if params[0].endswith("schema_version") else self.adoption_installed
            return FakeCursor([(1 if installed else None,)])
        if '".schema_version WHERE id=1' in text:
            return FakeCursor([(self.protocol,)])
        if '".fleets WHERE source_schema=' in text:
            return FakeCursor([self.fleet] if self.fleet is not None else [])
        if '".roles WHERE fleet=' in text:
            return FakeCursor(self.roles)
        if '".worker_adoption WHERE fleet=' in text:
            return FakeCursor([self.adoption_row] if self.adoption_row is not None else [])
        raise AssertionError(f"unexpected statement: {text}")

    def count(self, fragment: str) -> int:
        return sum(1 for text, _ in self.calls if fragment in text)


def role_row(*, service_id="", state="accepting", drain_request="", generation="gen-1",
             source_sha=BUILD_SHA, deployment="", build=""):
    return ("fleet-1", generation, "worker", "svc-name", service_id, source_sha,
            CLUSTER_POLICY, ROLE_POLICY, deployment, build, state, drain_request)


def make_admission(stub, *, deployment="", build="", bridge=False):
    settings = SimpleNamespace(
        taskonaut_build_sha=BUILD_SHA, taskonaut_database_schema=SOURCE_SCHEMA, temporal_queue=QUEUE,
        worker_deployment=deployment, worker_build_id=build, worker_adoption_bridge=bridge,
    )
    check_owner = Mock()

    @contextmanager
    def connect(*, write_scope=None):
        yield SimpleNamespace(raw=stub, check_owner=check_owner, begin_write=Mock())

    product = SimpleNamespace(
        settings=settings,
        store=SimpleNamespace(connect=connect, database=SimpleNamespace(check_owner=Mock())),
    )
    config = SimpleNamespace(native_schema=NATIVE_SCHEMA, local_rehearsal=False)
    runtime = SimpleNamespace(product=product, product_config=config, settings=settings)
    life = SimpleNamespace(
        runtime=runtime, role="worker", quiescence=SimpleNamespace(identity=lambda: dict(IDENTITY)),
    )
    return FleetAdmission(life), check_owner


class ObservationQueries(unittest.TestCase):
    def test_observation_probes_existence_once_per_round_trip(self):
        # A named-contract fleet admits without an adoption receipt, so the
        # optional worker_adoption table stays missing in this fixture.
        stub = RegistryStub(fleet=FLEET_ROW, roles=[role_row(deployment="dep-1", build="build-1")])
        with clean_env():
            admission, check_owner = make_admission(stub, deployment="dep-1", build="build-1")
            role = admission._observe()
        self.assertEqual(role["state"], "accepting")
        check_owner.assert_called_once_with()
        probes = [text for text, _ in stub.calls if "to_regclass" in text]
        self.assertEqual(probes, ["SELECT to_regclass(%s), to_regclass(%s)"])

    def test_missing_registry_schema_stays_unavailable(self):
        stub = RegistryStub(registry=False)
        with clean_env():
            admission, _ = make_admission(stub)
            self.assertIsNone(admission._observe())
        self.assertEqual(stub.count(".fleets WHERE"), 0)
        self.assertEqual(stub.count(".roles WHERE"), 0)
        self.assertEqual(stub.count(".schema_version WHERE"), 0)

    def test_required_admission_without_registry_fails_closed(self):
        stub = RegistryStub(registry=False)
        with clean_env(TASKONAUT_FLEET_REQUIRED="true"):
            admission, _ = make_admission(stub)
            with self.assertRaises(FleetAdmissionError) as raised:
                admission._observe()
        self.assertEqual(str(raised.exception), "fleet_admission_not_enabled")

    def test_disabled_fleet_stays_unavailable(self):
        stub = RegistryStub(fleet=("fleet-1", SOURCE_SCHEMA, NATIVE_SCHEMA, QUEUE, False), roles=[role_row()])
        with clean_env():
            admission, _ = make_admission(stub)
            self.assertIsNone(admission._observe())
        self.assertEqual(stub.count(".roles WHERE"), 0)

    def test_protocol_mismatch_fails_closed(self):
        stub = RegistryStub(protocol="unknown-protocol", fleet=FLEET_ROW, roles=[role_row()])
        with clean_env():
            admission, _ = make_admission(stub)
            with self.assertRaises(FleetAdmissionError) as raised:
                admission._observe()
        self.assertEqual(str(raised.exception), "fleet_admission_protocol_unsupported")

    def test_unregistered_service_fails_closed(self):
        stub = RegistryStub(fleet=FLEET_ROW, roles=[])
        with clean_env():
            admission, _ = make_admission(stub)
            with self.assertRaises(FleetAdmissionError) as raised:
                admission._observe()
        self.assertEqual(str(raised.exception), "fleet_admission_service_unregistered")

    def test_service_change_fails_closed(self):
        stub = RegistryStub(fleet=FLEET_ROW, roles=[role_row(service_id="srv-other", deployment="dep-1", build="build-1")])
        with clean_env():
            admission, _ = make_admission(stub, deployment="dep-1", build="build-1")
            with self.assertRaises(FleetAdmissionError) as raised:
                admission._observe()
        self.assertEqual(str(raised.exception), "fleet_admission_service_changed")

    def test_contract_change_fails_closed(self):
        stub = RegistryStub(fleet=FLEET_ROW, roles=[role_row(source_sha="f" * 40, deployment="dep-1", build="build-1")])
        with clean_env():
            admission, _ = make_admission(stub, deployment="dep-1", build="build-1")
            with self.assertRaises(FleetAdmissionError) as raised:
                admission._observe()
        self.assertEqual(str(raised.exception), "fleet_admission_contract_changed")

    def test_unversioned_worker_without_receipt_fails_closed(self):
        # The optional worker_adoption table is missing: an unversioned
        # runtime without a durable receipt must not be admitted.
        stub = RegistryStub(fleet=FLEET_ROW, roles=[role_row()])
        with clean_env():
            admission, _ = make_admission(stub)
            with self.assertRaises(FleetAdmissionError) as raised:
                admission._observe()
        self.assertEqual(str(raised.exception), "worker_adoption_authorization_required")

    def test_bridge_worker_without_receipt_fails_closed(self):
        stub = RegistryStub(fleet=FLEET_ROW, roles=[role_row(deployment="dep-1", build="build-1")])
        with clean_env():
            admission, _ = make_admission(stub, deployment="dep-1", build="build-1", bridge=True)
            with self.assertRaises(FleetAdmissionError) as raised:
                admission._observe()
        self.assertEqual(str(raised.exception), "worker_adoption_authorization_required")

    def test_bridge_worker_with_active_receipt_is_admitted(self):
        binding = AdoptionBinding(
            fleet="fleet-1", source_schema=SOURCE_SCHEMA, native_schema=NATIVE_SCHEMA, queue=QUEUE,
            source_generation="gen-0", target_generation="gen-1", source_sha=BUILD_SHA,
            deployment="dep-1", build="build-1", cluster_policy=CLUSTER_POLICY,
            configuration_digest="e" * 64,
        )
        stub = RegistryStub(
            fleet=FLEET_ROW, roles=[role_row(deployment="dep-1", build="build-1")],
            adoption_installed=True,
            adoption_row=(ADOPTION_PROTOCOL, "req-1", asdict(binding), binding.digest, "active"),
        )
        with clean_env():
            admission, _ = make_admission(stub, deployment="dep-1", build="build-1", bridge=True)
            role = admission._observe()
        self.assertEqual(role["state"], "accepting")
        self.assertEqual(stub.count(".worker_adoption WHERE fleet="), 1)
        self.assertEqual(len([text for text, _ in stub.calls if "to_regclass" in text]), 1)

    def test_other_callers_probe_each_table_where_read(self):
        stub = RegistryStub(registry=True, adoption_installed=True)
        registry = FleetRegistry(stub)
        self.assertTrue(registry.installed())
        self.assertTrue(WorkerAdoption(registry).installed())
        self.assertEqual(stub.count("to_regclass"), 2)


class DrainObservation(unittest.IsolatedAsyncioTestCase):
    async def test_draining_role_is_observed_as_sealed(self):
        stub = RegistryStub(fleet=FLEET_ROW, roles=[role_row(state="draining", drain_request="req-9", deployment="dep-1", build="build-1")])
        with clean_env():
            admission, _ = make_admission(stub, deployment="dep-1", build="build-1")
            admission.registered = True
            self.assertTrue(await admission.refresh())
        self.assertTrue(admission.sealed)
        self.assertEqual(admission.request_id, "req-9")

    async def test_lost_service_binding_fails_closed_unless_starting(self):
        stub = RegistryStub(fleet=FLEET_ROW, roles=[role_row(service_id=None, deployment="dep-1", build="build-1")])
        with clean_env():
            admission, _ = make_admission(stub, deployment="dep-1", build="build-1")
            admission.registered = True
            with self.assertRaises(FleetAdmissionError) as raised:
                await admission.refresh()
        self.assertEqual(str(raised.exception), "fleet_admission_service_binding_lost")


class QuiescenceStub:
    """Mirrors the real lifecycle: a begun drain removes the process from readiness."""

    def __init__(self):
        self.requested = False
        self.begin = Mock(side_effect=self._begin)

    def _begin(self, identity, request_id):
        self.requested = True

    def identity(self):
        return {}


def make_watch_lifecycle(*, admission):
    product = SimpleNamespace(store=SimpleNamespace(database=SimpleNamespace(check_owner=Mock())))
    runtime = SimpleNamespace(product=product, product_config=SimpleNamespace(role="worker"))
    life = ProductRoleLifecycle(runtime)
    life.admission = admission
    life.broker = None
    life.handoff = None
    life.worker = None
    life.retire = Mock()
    life.quiescence = QuiescenceStub()
    return life


class WatchFence(unittest.IsolatedAsyncioTestCase):
    async def test_healthy_cycle_relies_on_observation_fence(self):
        admission = SimpleNamespace(
            refresh=AsyncMock(return_value=True), sealed=False, request_id="", registered=True,
        )
        life = make_watch_lifecycle(admission=admission)
        with patch.object(product_lifecycle, "source_io", new=AsyncMock()) as io, \
             patch("asyncio.sleep", new=AsyncMock(side_effect=[None, asyncio.CancelledError()])), \
             self.assertRaises(asyncio.CancelledError):
            await asyncio.create_task(life.watch())
        self.assertEqual(io.await_count, 0)
        self.assertEqual(admission.refresh.await_count, 2)

    async def test_sealed_admission_begins_quiescence(self):
        admission = SimpleNamespace(
            refresh=AsyncMock(return_value=True), sealed=True, request_id="req-9", registered=True,
        )
        life = make_watch_lifecycle(admission=admission)
        with patch.object(product_lifecycle, "source_io", new=AsyncMock()), \
             patch("asyncio.sleep", new=AsyncMock(side_effect=[None, asyncio.CancelledError()])), \
             self.assertRaises(asyncio.CancelledError):
            await asyncio.create_task(life.watch())
        life.quiescence.begin.assert_called_once_with({}, "req-9")

    async def test_busy_cycle_fences_ownership_on_owner_session(self):
        # DatabaseBusyError is the only contention classification tolerated.
        admission = SimpleNamespace(
            refresh=AsyncMock(side_effect=DatabaseBusyError("busy")), sealed=False, request_id="", registered=True,
        )
        life = make_watch_lifecycle(admission=admission)
        with patch.object(product_lifecycle, "source_io", new=AsyncMock()) as io, \
             patch("asyncio.sleep", new=AsyncMock(side_effect=[None, asyncio.CancelledError()])), \
             self.assertRaises(asyncio.CancelledError):
            await asyncio.create_task(life.watch())
        self.assertEqual(io.await_count, 2)
        self.assertTrue(life.admission_busy)

    async def test_ownership_loss_during_busy_retires_process(self):
        admission = SimpleNamespace(
            refresh=AsyncMock(side_effect=DatabaseBusyError("busy")), sealed=False, request_id="", registered=True,
        )
        life = make_watch_lifecycle(admission=admission)
        io = AsyncMock(side_effect=DatabaseError("Postgres ownership was lost."))
        with patch.object(product_lifecycle, "source_io", new=io):
            await life.watch()
        self.assertTrue(life.failed)
        life.retire.assert_called_once_with()
        self.assertEqual(io.await_count, 1)

    async def test_missing_admission_keeps_owner_session_check(self):
        life = make_watch_lifecycle(admission=None)
        with patch.object(product_lifecycle, "source_io", new=AsyncMock()) as io, \
             patch("asyncio.sleep", new=AsyncMock(side_effect=[None, asyncio.CancelledError()])), \
             self.assertRaises(asyncio.CancelledError):
            await asyncio.create_task(life.watch())
        self.assertEqual(io.await_count, 2)


if __name__ == "__main__":
    unittest.main()