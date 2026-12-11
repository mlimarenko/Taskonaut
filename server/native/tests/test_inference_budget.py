"""Standing inference budget: wire ceiling, tariff reservation and durable cap."""

import asyncio
import hashlib
import json
import os
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx2 as httpx
from cryptography.fernet import Fernet
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from taskonaut.agent_graph_models import AgentGraphAdmission
from taskonaut.deployment import amend_operating_grant, approve_operating_grant
from taskonaut.deployment_config import (
    InstallationError,
    configuration,
    new_state,
    read_state,
    validate_operating_budget,
    write_state,
)
from taskonaut.inference_budget import (
    InferenceBudget,
    OperatingInferenceGrant,
    grant_history_entry,
    read_grant_history,
    validate_amendment,
    validate_grant_chain,
)
from taskonaut.inference_routes import SUBSCRIPTION_BASE, InferenceRoute
from taskonaut.inference_usage import (
    INFERENCE_ACTIVITY,
    InferenceActivity,
    InferenceUsage,
    InferenceUsageTransport,
)
from taskonaut.models import Session, Turn, User
from taskonaut.product_inference import (
    InferenceAdmissionError,
    ProductInferenceRequest,
    ProductInferenceService,
    read_standing_budget,
)
from taskonaut.settings import Settings


def budget(**changes):
    values = {
        "output_limit": 100,
        "max_input_tokens": 1024,
        "request_bytes": 64 * 1024,
        "max_cost_usd": Decimal("0.001"),
        "tariffs": ({"alias": "test", "input_usd_per_million": Decimal("0.5"),
                     "output_usd_per_million": Decimal(1)},),
    }
    return InferenceBudget.model_validate({**values, **changes})


OPERATING_SINCE = datetime(2026, 11, 6, 9, 30, 12, 701722, tzinfo=UTC)
OPERATING_PREDECESSOR_TARIFFS = (
    {"alias": "deepseek", "input_usd_per_million": Decimal("0.28"),
     "output_usd_per_million": Decimal("0.42")},
)
OPERATING_TARIFFS = (
    *OPERATING_PREDECESSOR_TARIFFS,
    {"alias": "gpt-6.1-sol", "input_usd_per_million": Decimal(2), "output_usd_per_million": Decimal(10)},
    {"alias": "gpt-6.1-terra", "input_usd_per_million": Decimal(1), "output_usd_per_million": Decimal(5)},
    {"alias": "gpt-6-luna", "input_usd_per_million": Decimal("0.1"), "output_usd_per_million": Decimal("0.5")},
    {"alias": "gpt-6-astra", "input_usd_per_million": Decimal(10), "output_usd_per_million": Decimal(50)},
)


def operating_budget(*, max_input_tokens=1048576, request_bytes=262144, tariffs=OPERATING_PREDECESSOR_TARIFFS,
                     **changes):
    values = {
        "output_limit": 1024,
        "max_input_tokens": max_input_tokens,
        "request_bytes": request_bytes,
        "max_cost_usd": Decimal(10),
        "since": OPERATING_SINCE,
        "tariffs": tariffs,
    }
    return InferenceBudget.model_validate({**values, **changes})


def grant(budget_value, *, predecessor=None, grant_id="operating", owner="owner",
          acceptance="acceptance/initial", source_revision="b" * 40, target_revision="a" * 40,
          predecessor_configuration_sha256="c" * 64, source_state_sha256="d" * 64):
    if predecessor is None:
        predecessor = budget(request_bytes=64 * 1024, max_input_tokens=262144)
    return OperatingInferenceGrant(
        version=1, grant_id=grant_id, owner_reference=owner, acceptance_reference=acceptance,
        budget=budget_value, budget_digest=budget_value.digest,
        predecessor_budget=predecessor, predecessor_digest=predecessor.digest,
        predecessor_configuration_sha256=predecessor_configuration_sha256,
        source_state_sha256=source_state_sha256,
        source_revision=source_revision, target_revision=target_revision,
    )


def private_json(directory, name, value):
    path = Path(directory) / name
    data = json.dumps(value).encode()
    path.write_bytes(data)
    path.chmod(0o600)
    return str(path), hashlib.sha256(data).hexdigest()


def operating_amendment_fixture(directory):
    source_revision = "b" * 40
    target_revision = "a" * 40
    current_budget = operating_budget()
    amended_budget = operating_budget(max_input_tokens=524288, request_bytes=131072,
                                      tariffs=OPERATING_TARIFFS)
    unscoped = budget(request_bytes=64 * 1024, max_input_tokens=262144)
    current = grant(current_budget, predecessor=unscoped, acceptance="acceptance/original",
                    source_revision=source_revision, target_revision=target_revision,
                    predecessor_configuration_sha256="c" * 64, source_state_sha256="d" * 64)
    env = {
        "DATA_DIR": directory, "TASKONAUT_DATABASE_URL": "postgresql://localhost/taskonaut",
        "OBJECT_STORAGE_BUCKET": "example", "TASKONAUT_PUBLIC_URL": "https://example.invalid",
        "TASKONAUT_BUILD_SHA": target_revision, "TEMPORAL_ADDRESS": "localhost:7233",
        "TEMPORAL_NAMESPACE": "taskonaut", "TASKONAUT_INSTALL_TOPOLOGY": "split",
        "TASKONAUT_INFERENCE_BUDGET": unscoped.model_dump_json(),
    }
    state = new_state(env, configuration(env, None))
    state.update(phase="upgrading", revision=source_revision,
                 upgrade={"source": source_revision, "target": target_revision, "phase": "drained"},
                 operating_inference_grant=current.model_dump(mode="json"))
    write_state(env, state)
    state_digest = hashlib.sha256((Path(directory) / "installation.json").read_bytes()).hexdigest()
    predecessor_env = {**env, "TASKONAUT_INFERENCE_BUDGET": current_budget.model_dump_json()}
    predecessor_path, predecessor_hash = private_json(directory, "predecessor.json", predecessor_env)
    amended = grant(amended_budget, predecessor=current_budget, acceptance="acceptance/DEMO",
                    source_revision=source_revision, target_revision=target_revision,
                    predecessor_configuration_sha256=predecessor_hash,
                    source_state_sha256=state_digest)
    manifest_path, manifest_hash = private_json(directory, "amended.json", amended.model_dump(mode="json"))
    new_env = {**env, "TASKONAUT_INFERENCE_BUDGET": amended_budget.model_dump_json()}
    args = SimpleNamespace(manifest=manifest_path, manifest_sha256=manifest_hash,
        predecessor_configuration=predecessor_path, predecessor_sha256=predecessor_hash,
        state_sha256=state_digest, timeout=1)
    return SimpleNamespace(
        env=env, new_env=new_env, state=state, current=current, amended=amended,
        current_budget=current_budget, amended_budget=amended_budget, args=args,
        predecessor_path=predecessor_path, predecessor_hash=predecessor_hash,
        manifest_path=manifest_path, manifest_hash=manifest_hash, state_digest=state_digest,
        source_revision=source_revision, target_revision=target_revision,
    )


class OperatingGrantChainTests(unittest.TestCase):
    def setUp(self):
        self.previous_budget = operating_budget()
        self.previous = grant(self.previous_budget)
        self.amended_budget = operating_budget(
            max_input_tokens=524288, request_bytes=131072, tariffs=OPERATING_TARIFFS)
        self.amended = grant(
            self.amended_budget, predecessor=self.previous_budget, acceptance="acceptance/DEMO")

    def test_amendment_tightens_bounds_adds_aliases_and_prices_reservations(self):
        validate_amendment(self.previous, self.amended)
        validate_grant_chain([self.previous, self.amended])
        self.assertEqual(self.amended_budget.max_input_tokens, 4 * self.amended_budget.request_bytes)
        self.assertEqual(self.amended_budget.reservation("gpt-6.1-sol"), Decimal("1.058816"))
        self.assertEqual(self.amended_budget.reservation("gpt-6.1-terra"), Decimal("0.529408"))
        self.assertEqual(self.amended_budget.reservation("gpt-6-luna"), Decimal("0.0529408"))
        self.assertEqual(self.amended_budget.reservation("gpt-6-astra"), Decimal("5.29408"))
        self.assertEqual(self.amended_budget.tariff("deepseek"), self.previous_budget.tariff("deepseek"))

    def test_amendment_refuses_refund_identity_and_bound_changes(self):
        cases = {
            "since": {"since": OPERATING_SINCE + timedelta(microseconds=1)},
            "cap": {"max_cost_usd": Decimal(9)},
        }
        for name, changes in cases.items():
            with self.subTest(name=name):
                changed_budget = operating_budget(
                    max_input_tokens=524288, request_bytes=131072,
                    tariffs=OPERATING_TARIFFS, **changes)
                changed = grant(changed_budget, predecessor=self.previous_budget,
                                acceptance="acceptance/" + name.replace(" ", "_"))
                with self.assertRaises(ValueError):
                    validate_amendment(self.previous, changed)
        tight_budget = operating_budget(max_input_tokens=524288, request_bytes=131072,
                                        tariffs=OPERATING_TARIFFS)
        tight = grant(tight_budget, predecessor=self.previous_budget, acceptance="acceptance/tight")
        for name, changes in (
            ("input increase", {"max_input_tokens": 1048576, "request_bytes": 131072}),
            ("byte increase", {"max_input_tokens": 1048576, "request_bytes": 262144}),
        ):
            with self.subTest(name=name):
                changed = grant(operating_budget(tariffs=OPERATING_TARIFFS, **changes),
                                predecessor=tight_budget,
                                acceptance="acceptance/" + name.replace(" ", "_"))
                with self.assertRaises(ValueError):
                    validate_amendment(tight, changed)
        for change in ({"grant_id": "other"}, {"owner": "other"},
                       {"acceptance": "acceptance/initial"}):
            with self.subTest(change=change):
                changed = grant(self.amended_budget, predecessor=self.previous_budget, **change)
                with self.assertRaises(ValueError):
                    validate_amendment(self.previous, changed)

    def test_amendment_refuses_output_change_and_inconsistent_input_pair(self):
        output_budget = operating_budget(output_limit=512, max_input_tokens=524288,
                                         request_bytes=131072, tariffs=OPERATING_TARIFFS)
        with self.assertRaises(ValueError):
            validate_amendment(self.previous, grant(
                output_budget, predecessor=self.previous_budget, acceptance="acceptance/output"))
        with self.assertRaises(ValueError):
            grant(operating_budget(max_input_tokens=524288, request_bytes=131073,
                                   tariffs=OPERATING_TARIFFS), predecessor=self.previous_budget)

    def test_amendment_may_raise_output_limit_to_the_hard_cap(self):
        raised = operating_budget(output_limit=8192, tariffs=OPERATING_TARIFFS)
        validate_amendment(self.previous, grant(
            raised, predecessor=self.previous_budget, acceptance="acceptance/output-8192"))

    def test_amendment_raises_cost_ceiling_only_with_a_new_owner_acceptance(self):
        raised = operating_budget(max_cost_usd=Decimal(50), tariffs=OPERATING_TARIFFS)
        validate_amendment(self.previous, grant(
            raised, predecessor=self.previous_budget, acceptance="acceptance/cap-50"))
        with self.assertRaises(ValueError):
            grant(operating_budget(max_cost_usd=Decimal("50.01"), tariffs=OPERATING_TARIFFS),
                  predecessor=self.previous_budget, acceptance="acceptance/cap-over-hard-limit")

    def test_amendment_retains_every_existing_alias_at_its_exact_price(self):
        removed = operating_budget(
            max_input_tokens=524288, request_bytes=131072,
            tariffs=tuple(tariff for tariff in OPERATING_TARIFFS if tariff["alias"] != "deepseek"))
        with self.assertRaises(ValueError):
            validate_amendment(self.previous, grant(
                removed, predecessor=self.previous_budget, acceptance="acceptance/remove"))
        repriced_tariffs = tuple(
            {**tariff, "input_usd_per_million": Decimal("0.29")}
            if tariff["alias"] == "deepseek" else tariff
            for tariff in OPERATING_TARIFFS
        )
        repriced = operating_budget(max_input_tokens=524288, request_bytes=131072,
                                    tariffs=repriced_tariffs)
        with self.assertRaises(ValueError):
            validate_amendment(self.previous, grant(
                repriced, predecessor=self.previous_budget, acceptance="acceptance/reprice"))
        with self.assertRaises(ValueError):
            operating_budget(max_input_tokens=524288, request_bytes=131072,
                             tariffs=(*OPERATING_TARIFFS, OPERATING_TARIFFS[-1]))
        too_many = tuple({"alias": f"extra-{index}", "input_usd_per_million": Decimal(1),
                          "output_usd_per_million": Decimal(1)} for index in range(65))
        with self.assertRaises(ValueError):
            operating_budget(tariffs=too_many)

    def test_chain_requires_linked_grants_and_a_current_tail(self):
        with self.assertRaises(ValueError):
            validate_grant_chain([])
        other = grant(self.amended_budget, predecessor=self.previous_budget,
                      acceptance="acceptance/other")
        with self.assertRaises(ValueError):
            validate_grant_chain([self.previous, self.amended, other])
        wrong_tail = grant(
            self.amended_budget, predecessor=budget(request_bytes=64 * 1024, max_input_tokens=262144),
            acceptance="acceptance/wrong-tail")
        with self.assertRaises(ValueError):
            validate_grant_chain([self.previous, wrong_tail])

    def test_response_admission_keeps_the_output_ceiling_without_a_byte_cap(self):
        wire = {"max_output_tokens": 1024, "num_retries": 0, "disable_fallbacks": True}
        self.amended_budget.validate_wire("gpt-6.1-sol", wire)
        with self.assertRaises(ValueError):
            self.amended_budget.validate_wire(
                "gpt-6.1-sol", {**wire, "max_output_tokens": 1025})

    def test_history_entry_binds_the_full_previous_grant(self):
        entry = grant_history_entry(self.previous)
        self.assertEqual(entry["grant"], self.previous.model_dump(mode="json"))
        self.assertEqual(entry["grant_sha256"], self.previous.canonical_sha256)
        changed = self.previous.model_copy(update={"acceptance_reference": "acceptance/changed"})
        self.assertNotEqual(changed.canonical_sha256, self.previous.canonical_sha256)


class OperatingGrantTests(unittest.IsolatedAsyncioTestCase):
    async def test_stopped_upgrade_target_replacement_preserves_grant_and_refuses_drift(self):
        from taskonaut.deployment import replace_upgrade_target

        with tempfile.TemporaryDirectory() as directory:
            env = {"DATA_DIR": directory, "TASKONAUT_DATABASE_URL": "postgresql://localhost/taskonaut",
                   "OBJECT_STORAGE_BUCKET": "example", "TASKONAUT_PUBLIC_URL": "https://example.invalid",
                   "TASKONAUT_BUILD_SHA": "c" * 40, "TEMPORAL_ADDRESS": "localhost:7233",
                   "TEMPORAL_NAMESPACE": "taskonaut", "TASKONAUT_INSTALL_TOPOLOGY": "split"}
            prior = budget(request_bytes=262144, max_input_tokens=65536)
            prospective = budget(request_bytes=262144, max_input_tokens=1048576, output_limit=1024,
                                 max_cost_usd=Decimal(10), since=datetime.now(UTC) - timedelta(seconds=1))
            grant = OperatingInferenceGrant(version=1, grant_id="grant", owner_reference="owner",
                acceptance_reference="acceptance", budget=prospective, budget_digest=prospective.digest,
                predecessor_budget=prior, predecessor_digest=prior.digest,
                predecessor_configuration_sha256="a" * 64, source_state_sha256="b" * 64,
                source_revision="a" * 40, target_revision="b" * 40).model_dump(mode="json")
            state = new_state(env, configuration(env, None))
            worker = {"pid": 12345, "backend_start": "2026-01-01T00:00:00+00:00",
                      "source_policy": "c" * 64, "worker_policy": "d" * 64}
            intent = {"protocol": 1, "core": "pydantic-v1", "native_schema": "taskonaut_native",
                      "task_queue": "taskonaut-native-v1", "expected_generation": 59,
                      "request_key": "fixture", "expected_worker": worker}
            state.update(phase="upgrading", revision="a" * 40, operating_inference_grant=grant,
                         upgrade={"source": "a" * 40, "target": "b" * 40, "phase": "drained",
                                  "generation": 60, "drain_command": intent},
                         historical_receipt={"qualification": "failed"})
            write_state(env, state)
            env["TASKONAUT_INFERENCE_BUDGET"] = prospective.model_dump_json()
            path = Path(directory) / "installation.json"
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            args = SimpleNamespace(expected_old_target="b" * 40, new_target="c" * 40, state_sha256=digest,
                                   acceptance_reference="acceptance/fixture", timeout=1)
            @asynccontextmanager
            async def fence(*args, **kwargs):
                yield

            @asynccontextmanager
            async def refused(*args, **kwargs):
                raise InstallationError("owner or pause changed")
                yield

            with patch("taskonaut.deployment.deployment_bootstrap.installation_lock", fence), \
                 patch("taskonaut.deployment_guard.split_guard", fence):
                for phase, upgrade_phase in (("initialized", "drained"), ("upgrading", "migrating"),
                                             ("upgrading", "awaiting_resume")):
                    modified = {**state, "phase": phase, "upgrade": {**state["upgrade"], "phase": upgrade_phase}}
                    write_state(env, modified)
                    blocked_args = SimpleNamespace(**{**vars(args), "state_sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
                    with self.subTest(phase=phase, upgrade_phase=upgrade_phase), self.assertRaises(InstallationError):
                        await replace_upgrade_target(blocked_args, env)
                    self.assertEqual(read_state(env), modified)
                wrong_pause = {**state, "upgrade": {**state["upgrade"], "generation": 61}}
                write_state(env, wrong_pause)
                wrong_args = SimpleNamespace(**{**vars(args), "state_sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
                with self.assertRaises(InstallationError):
                    await replace_upgrade_target(wrong_args, env)
                self.assertEqual(read_state(env), wrong_pause)
                write_state(env, state)
                for changed in ({"state_sha256": "0" * 64}, {"expected_old_target": "d" * 40},
                                {"new_target": "d" * 40}, {"acceptance_reference": ""}):
                    bad = SimpleNamespace(**{**vars(args), **changed})
                    with self.subTest(changed=changed), self.assertRaises(InstallationError):
                        await replace_upgrade_target(bad, env)
                    self.assertEqual(path.read_bytes(), json.dumps(state, sort_keys=True).encode() + b"\n")
                with patch("taskonaut.deployment_guard.split_guard", refused), self.assertRaises(InstallationError):
                    await replace_upgrade_target(args, env)
                self.assertEqual(read_state(env), state)
                result = await replace_upgrade_target(args, env)
                updated = read_state(env)
                self.assertEqual(result["target"], "c" * 40)
                self.assertEqual(updated["operating_inference_grant"], grant)
                self.assertEqual(updated["historical_receipt"], state["historical_receipt"])
                self.assertEqual(updated["upgrade"]["drain_command"], state["upgrade"]["drain_command"])
                self.assertEqual(updated["upgrade"]["target_replacements"], [{
                    "previous_target": "b" * 40, "new_target": "c" * 40,
                    "predecessor_state_sha256": digest, "acceptance_reference": "acceptance/fixture"}])
                configured = Settings(_env_file=None, data_dir=Path(directory) / "pydantic",
                    installation_root=Path(directory), product_mode="existing",
                    database_url=env["TASKONAUT_DATABASE_URL"], inference_budget=prospective,
                    default_model="test", model_routes=[InferenceRoute(alias="test", model="test-model", transport="litellm")])
                self.assertEqual(configured.inference_budget.digest, prospective.digest)
                from taskonaut.product_config import load_product_config
                from taskonaut.product_start import _settings
                runtime_values = configuration(env, updated, role="worker")
                runtime_values.update(TASKONAUT_MODEL="test", TASKONAUT_MODEL_ROUTES=json.dumps([
                    {"alias": "test", "model": "test-model", "transport": "litellm"}]))
                with patch.dict(os.environ, runtime_values, clear=True):
                    runtime_settings = _settings(load_product_config(runtime_values))
                self.assertEqual(runtime_settings.inference_budget.digest, prospective.digest)
                self.assertEqual(runtime_settings.data_dir, Path(directory) / "pydantic")
                with self.assertRaises(InstallationError):
                    await replace_upgrade_target(args, env)

    async def test_existing_product_uses_installation_root_for_approved_budget(self):
        from taskonaut.deployment_checks import settings as installation_settings
        from taskonaut.product_config import load_product_config
        from taskonaut.product_start import _settings
        from taskonaut.settings import _operating_candidate

        with tempfile.TemporaryDirectory() as directory:
            prior = budget(request_bytes=262144, max_input_tokens=65536)
            prospective = budget(request_bytes=262144, max_input_tokens=1048576, output_limit=1024,
                                 max_cost_usd=Decimal(10), since=datetime.now(UTC) - timedelta(seconds=1))
            grant = OperatingInferenceGrant(version=1, grant_id="grant", owner_reference="owner",
                acceptance_reference="acceptance", budget=prospective, budget_digest=prospective.digest,
                predecessor_budget=prior, predecessor_digest=prior.digest,
                predecessor_configuration_sha256="a" * 64, source_state_sha256="b" * 64,
                source_revision="a" * 40, target_revision="b" * 40)
            env = {"DATA_DIR": directory, "TASKONAUT_PRODUCT_MODE": "existing", "TASKONAUT_RUNTIME_ROLE": "worker",
                "TASKONAUT_DATABASE_URL": "postgresql://localhost/retained", "TASKONAUT_DATABASE_SCHEMA": "taskonaut",
                "TASKONAUT_NATIVE_SCHEMA": "taskonaut_n", "TASKONAUT_SCHEMA_MODE": "verify",
                "TASKONAUT_NATIVE_SCHEMA_MODE": "verify", "TASKONAUT_DATABASE_INITIALIZE": "false",
                "TEMPORAL_ENABLED": "true", "TASKONAUT_SEPARATE_BROKER": "true",
                "TASKONAUT_COORDINATOR_HANDOFF": "true", "SESSION_SECRET": "x" * 32,
                "ENCRYPTION_KEY": Fernet.generate_key().decode(), "TASKONAUT_NATIVE_ENCRYPTION_KEY": "y" * 32,
                "TASKONAUT_NATIVE_KEY_FORMAT": "sha256-text-fernet-v1",
                "TASKONAUT_NATIVE_OBJECT_FORMAT": "fernet-hmac-sha256-v1", "TASKONAUT_NATIVE_OBJECT_PREFIX": "retained/native",
                "OBJECT_STORAGE_BUCKET": "example", "OBJECT_STORAGE_PREFIX": "retained/product",
                "TEMPORAL_ADDRESS": "localhost:7233", "TEMPORAL_NAMESPACE": "retained",
                "TASKONAUT_PUBLIC_URL": "https://example.invalid", "TASKONAUT_NATIVE_TASK_QUEUE": "retained-native-v1",
                "TASKONAUT_MODEL": "test", "TASKONAUT_MODEL_ROUTES": json.dumps([
                    {"alias": "test", "model": "test-model", "transport": "litellm"}]),
                "TASKONAUT_INFERENCE_BUDGET": prospective.model_dump_json()}
            state = {"version": 2, "scope_protocol": 2, "scope": "scope", "product_schema": "retained",
                "native_schema": "retained_n", "phase": "initialized",
                "secrets": {name: "fixture" for name in ("WORKSPACE_PASSWORD", "SESSION_SECRET", "ENCRYPTION_KEY",
                            "TASKONAUT_NATIVE_ENCRYPTION_KEY")}, "operating_inference_grant": grant.model_dump(mode="json")}
            write_state(env, state)
            self.assertIsNone(_operating_candidate.get())
            with patch.dict(os.environ, env, clear=True):
                native = _settings(load_product_config(env))
                checked = installation_settings(env)
            self.assertEqual(native.data_dir, Path(directory) / "pydantic")
            self.assertEqual(checked.data_dir, native.data_dir)
            self.assertEqual(native.inference_budget.digest, prospective.digest)
            self.assertEqual(native.installation_root, Path(directory))
            with patch.dict(os.environ, env, clear=True):
                for changed in ({**env, "DATA_DIR": str(Path(directory) / "missing")},
                                {**env, "TASKONAUT_INFERENCE_BUDGET": budget(since=prospective.since).model_dump_json()}):
                    with self.assertRaises((ValueError, InstallationError)):
                        _settings(load_product_config(changed)) if changed["DATA_DIR"] != directory else installation_settings(changed)
                no_grant = {key: value for key, value in state.items() if key != "operating_inference_grant"}
                write_state(env, no_grant)
                with self.assertRaises(ValueError):
                    _settings(load_product_config(env))
                with patch.dict(os.environ, {}, clear=True):
                    standalone = Settings(_env_file=None, data_dir=Path(directory))
                self.assertEqual(standalone.data_dir, Path(directory))
                write_state(env, state)
                (Path(directory) / "installation.json").chmod(0o644)
                with self.assertRaises(ValueError):
                    _settings(load_product_config(env))
                (Path(directory) / "installation.json").chmod(0o600)
            with patch.dict(os.environ, {**env, "INSTALLATION_ROOT": directory}, clear=True), self.assertRaises(ValueError):
                Settings(_env_file=None, product_mode="existing", data_dir=Path(directory) / "pydantic")

    async def test_approval_pin_restart_and_drift(self):
        with tempfile.TemporaryDirectory() as directory:
            env = {"DATA_DIR": directory, "TASKONAUT_DATABASE_URL": "postgresql://localhost/taskonaut",
                   "OBJECT_STORAGE_BUCKET": "example", "TASKONAUT_PUBLIC_URL": "https://example.invalid",
                   "TASKONAUT_BUILD_SHA": "a" * 40, "TEMPORAL_ADDRESS": "localhost:7233",
                   "TEMPORAL_NAMESPACE": "taskonaut", "TASKONAUT_INSTALL_TOPOLOGY": "split"}
            predecessor = budget(request_bytes=262144, max_input_tokens=65536)
            old_env = {**env, "TASKONAUT_INFERENCE_BUDGET": predecessor.model_dump_json()}
            state = new_state(old_env, configuration(old_env, None))
            state.update(phase="upgrading", upgrade={"source": "b" * 40, "target": "a" * 40, "phase": "drained"},
                         revision="b" * 40)
            write_state(env, state)
            source_data = json.dumps(old_env).encode()
            state_digest = hashlib.sha256((Path(directory) / "installation.json").read_bytes()).hexdigest()
            prospective = budget(request_bytes=262144, max_input_tokens=1048576, output_limit=1024,
                                 max_cost_usd=Decimal(10), since=datetime.now(UTC) - timedelta(seconds=1))
            grant = OperatingInferenceGrant(version=1, grant_id="grant", owner_reference="owner",
                acceptance_reference="acceptance", budget=prospective, budget_digest=prospective.digest,
                predecessor_budget=predecessor, predecessor_digest=predecessor.digest,
                predecessor_configuration_sha256=hashlib.sha256(source_data).hexdigest(),
                source_state_sha256=state_digest, source_revision="b" * 40, target_revision="a" * 40)
            new_env = {**env, "TASKONAUT_INFERENCE_BUDGET": prospective.model_dump_json()}
            with self.assertRaises(InstallationError):
                configuration(new_env, state)
            direct = {"DATA_DIR": directory, "TASKONAUT_PRODUCT_MODE": "existing",
                      "installation_root": Path(directory),
                      "TASKONAUT_DATABASE_URL": env["TASKONAUT_DATABASE_URL"],
                      "TASKONAUT_INFERENCE_BUDGET": prospective, "TASKONAUT_MODEL": "test",
                      "TASKONAUT_MODEL_ROUTES": [InferenceRoute(alias="test", model="test-model", transport="litellm")]}
            with self.assertRaises(ValueError):
                Settings(_env_file=None, **direct)

            def private(name, value):
                path = Path(directory) / name
                data = json.dumps(value).encode()
                path.write_bytes(data)
                path.chmod(0o600)
                return str(path), hashlib.sha256(data).hexdigest()

            manifest, manifest_hash = private("grant.json", grant.model_dump(mode="json"))
            source, source_hash = private("source.json", old_env)
            args = SimpleNamespace(manifest=manifest, manifest_sha256=manifest_hash,
                predecessor_configuration=source, predecessor_sha256=source_hash,
                state_sha256=state_digest, timeout=1)
            args.manifest_sha256 = "0" * 64
            with self.assertRaises(InstallationError):
                await approve_operating_grant(args, new_env)
            self.assertEqual(read_state(env), state)
            args.manifest_sha256 = manifest_hash

            @asynccontextmanager
            async def fence(*args, **kwargs):
                yield

            pin = SimpleNamespace(generation=1, fingerprint="f" * 64)
            released = []

            @asynccontextmanager
            async def blocked(*args, **kwargs):
                try:
                    await asyncio.Event().wait()
                    yield
                finally:
                    released.append(True)

            with patch("taskonaut.deployment_guard.recorded_upgrade_pause", return_value=pin), \
                 patch("taskonaut.deployment.deployment_bootstrap.installation_lock", blocked), \
                 patch("taskonaut.deployment.deployment_checks.validate"), \
                 self.assertRaisesRegex(InstallationError, "timed out"):
                await approve_operating_grant(args, new_env)
            self.assertEqual(released, [True])
            self.assertEqual(read_state(env), state)
            released.clear()
            with patch("taskonaut.deployment_guard.recorded_upgrade_pause", return_value=pin), \
                 patch("taskonaut.deployment_guard.split_guard", blocked), \
                 patch("taskonaut.deployment.deployment_bootstrap.installation_lock", fence), \
                 patch("taskonaut.deployment.deployment_checks.validate"), \
                 self.assertRaisesRegex(InstallationError, "timed out"):
                await approve_operating_grant(args, new_env)
            self.assertEqual(released, [True])
            self.assertEqual(read_state(env), state)
            with patch("taskonaut.deployment_guard.recorded_upgrade_pause", return_value=pin), \
                 patch("taskonaut.deployment_guard.split_guard", fence), \
                 patch("taskonaut.deployment.deployment_bootstrap.installation_lock", fence), \
                 patch("taskonaut.deployment.deployment_checks.validate"):
                await approve_operating_grant(args, new_env)
                approved = read_state(new_env)
                self.assertEqual(approved["operating_inference_grant"], grant.model_dump(mode="json"))
                settings = Settings(_env_file=None, **direct)
                self.assertEqual(settings.inference_budget.digest, prospective.digest)
                self.assertEqual(configuration(new_env, approved)["TASKONAUT_INFERENCE_BUDGET"],
                                 prospective.model_dump_json())
                self.assertEqual((await approve_operating_grant(args, new_env))["operating_grant"], "already_approved")
                self.assertEqual(read_state(new_env), approved)
                changed = prospective.model_copy(update={"max_cost_usd": Decimal(9)})
                with self.assertRaises(InstallationError):
                    configuration({**new_env, "TASKONAUT_INFERENCE_BUDGET": changed.model_dump_json()}, approved)
                later = prospective.model_copy(update={"since": prospective.since + timedelta(microseconds=1)})
                replacement = grant.model_copy(update={"budget": later, "budget_digest": later.digest})
                args.manifest, args.manifest_sha256 = private("replacement.json", replacement.model_dump(mode="json"))
                with self.assertRaises(InstallationError):
                    await approve_operating_grant(args, new_env)
                self.assertEqual(read_state(new_env), approved)
                args.manifest, args.manifest_sha256 = manifest, manifest_hash
                progressed = {**approved, "phase": "initialized", "revision": "a" * 40}
                progressed.pop("upgrade")
                write_state(env, progressed)
                self.assertEqual((await approve_operating_grant(args, new_env))["operating_grant"], "already_approved")
                self.assertEqual(read_state(env), progressed)
                args.state_sha256 = "0" * 64
                with self.assertRaises(InstallationError):
                    await approve_operating_grant(args, new_env)
                args.state_sha256 = state_digest
                with self.assertRaises(InstallationError):
                    await approve_operating_grant(args, {**new_env, "TASKONAUT_INFERENCE_BUDGET": changed.model_dump_json()})

    async def test_amendment_appends_history_retries_and_accepts_a_second_amendment(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = operating_amendment_fixture(directory)

            @asynccontextmanager
            async def fence(*args, **kwargs):
                yield

            pin = SimpleNamespace(generation=1, fingerprint="f" * 64)
            with patch("taskonaut.deployment_guard.recorded_upgrade_pause", return_value=pin), \
                 patch("taskonaut.deployment_guard.split_guard", fence), \
                 patch("taskonaut.deployment.deployment_bootstrap.installation_lock", fence), \
                 patch("taskonaut.deployment.deployment_checks.validate"):
                result = await amend_operating_grant(fixture.args, fixture.new_env)
                approved = read_state(fixture.new_env)
                self.assertEqual(result["operating_grant"], "amended")
                self.assertEqual(approved["operating_inference_grant"],
                                 fixture.amended.model_dump(mode="json"))
                history = approved["operating_inference_grant_history"]
                self.assertEqual(len(history), 1)
                self.assertEqual(history[0], grant_history_entry(fixture.current))
                self.assertEqual(approved["upgrade"], fixture.state["upgrade"])
                self.assertEqual(approved["revision"], fixture.state["revision"])
                self.assertEqual(configuration(fixture.new_env, approved)["TASKONAUT_INFERENCE_BUDGET"],
                                 fixture.amended_budget.model_dump_json())
                before = (Path(directory) / "installation.json").read_bytes()
                retry = await amend_operating_grant(fixture.args, fixture.new_env)
                self.assertEqual(retry["operating_grant"], "already_amended")
                self.assertEqual((Path(directory) / "installation.json").read_bytes(), before)
                replacement_budget = fixture.amended_budget.model_copy(
                    update={"max_cost_usd": Decimal(9)})
                replacement = fixture.amended.model_copy(
                    update={"budget": replacement_budget, "budget_digest": replacement_budget.digest})
                replacement_path, replacement_hash = private_json(
                    directory, "replacement.json", replacement.model_dump(mode="json"))
                replacement_args = SimpleNamespace(
                    **{**vars(fixture.args), "manifest": replacement_path,
                       "manifest_sha256": replacement_hash})
                with self.assertRaises(InstallationError):
                    await approve_operating_grant(replacement_args, fixture.new_env)
                self.assertEqual(read_state(fixture.new_env), approved)
                second_budget = operating_budget(
                    max_input_tokens=524288, request_bytes=131072,
                    tariffs=(*OPERATING_TARIFFS,
                             {"alias": "gpt-6.1-fifth", "input_usd_per_million": Decimal(1),
                              "output_usd_per_million": Decimal(1)}))
                predecessor2 = {**fixture.new_env,
                                "TASKONAUT_INFERENCE_BUDGET": fixture.amended_budget.model_dump_json()}
                predecessor2_path, predecessor2_hash = private_json(
                    directory, "predecessor2.json", predecessor2)
                state_digest2 = hashlib.sha256(
                    (Path(directory) / "installation.json").read_bytes()).hexdigest()
                second = grant(second_budget, predecessor=fixture.amended_budget,
                               acceptance="acceptance/DEMO-second",
                               source_revision=fixture.source_revision,
                               target_revision=fixture.target_revision,
                               predecessor_configuration_sha256=predecessor2_hash,
                               source_state_sha256=state_digest2)
                manifest2_path, manifest2_hash = private_json(
                    directory, "amended2.json", second.model_dump(mode="json"))
                args2 = SimpleNamespace(
                    manifest=manifest2_path, manifest_sha256=manifest2_hash,
                    predecessor_configuration=predecessor2_path,
                    predecessor_sha256=predecessor2_hash,
                    state_sha256=state_digest2, timeout=1)
                new_env2 = {**fixture.new_env,
                            "TASKONAUT_INFERENCE_BUDGET": second_budget.model_dump_json()}
                result2 = await amend_operating_grant(args2, new_env2)
                approved2 = read_state(new_env2)
                self.assertEqual(result2["operating_grant"], "amended")
                self.assertEqual(len(approved2["operating_inference_grant_history"]), 2)
                self.assertEqual(approved2["operating_inference_grant_history"][1],
                                 grant_history_entry(fixture.amended))
                self.assertEqual(approved2["operating_inference_grant"],
                                 second.model_dump(mode="json"))
                self.assertEqual(configuration(new_env2, approved2)["TASKONAUT_INFERENCE_BUDGET"],
                                 second_budget.model_dump_json())

    async def test_amendment_refuses_absent_grant_wrong_predecessor_and_fence_without_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = operating_amendment_fixture(directory)
            no_grant = {key: value for key, value in fixture.state.items()
                        if key != "operating_inference_grant"}
            write_state(fixture.env, no_grant)
            with self.assertRaises(InstallationError):
                await amend_operating_grant(fixture.args, fixture.new_env)
            self.assertEqual(read_state(fixture.env), no_grant)
            write_state(fixture.env, fixture.state)
            wrong_budget = budget(request_bytes=64 * 1024, max_input_tokens=262144)
            wrong = grant(fixture.amended_budget, predecessor=wrong_budget,
                          acceptance="acceptance/wrong-predecessor",
                          source_revision=fixture.source_revision,
                          target_revision=fixture.target_revision,
                          predecessor_configuration_sha256=fixture.predecessor_hash,
                          source_state_sha256=fixture.state_digest)
            wrong_path, wrong_hash = private_json(directory, "wrong.json", wrong.model_dump(mode="json"))
            wrong_args = SimpleNamespace(**{**vars(fixture.args),
                                            "manifest": wrong_path, "manifest_sha256": wrong_hash})
            with self.assertRaises(InstallationError):
                await amend_operating_grant(wrong_args, fixture.new_env)
            self.assertEqual(read_state(fixture.env), fixture.state)
            bad_args = SimpleNamespace(**{**vars(fixture.args), "manifest_sha256": "0" * 64})
            with self.assertRaises(InstallationError):
                await amend_operating_grant(bad_args, fixture.new_env)
            self.assertEqual(read_state(fixture.env), fixture.state)
            predecessor_bytes = Path(fixture.predecessor_path).read_bytes()
            Path(fixture.predecessor_path).write_bytes(b'{"changed":true}')
            with self.assertRaises(InstallationError):
                await amend_operating_grant(fixture.args, fixture.new_env)
            self.assertEqual(read_state(fixture.env), fixture.state)
            Path(fixture.predecessor_path).write_bytes(predecessor_bytes)
            drifted = {**fixture.state, "historical_receipt": {"drifted": True}}
            write_state(fixture.env, drifted)
            with self.assertRaises(InstallationError):
                await amend_operating_grant(fixture.args, fixture.new_env)
            self.assertEqual(read_state(fixture.env), drifted)
            write_state(fixture.env, fixture.state)

            @asynccontextmanager
            async def refused(*args, **kwargs):
                raise InstallationError("fence changed")
                yield

            pin = SimpleNamespace(generation=1, fingerprint="f" * 64)
            with patch("taskonaut.deployment_guard.recorded_upgrade_pause", return_value=pin), \
                 patch("taskonaut.deployment_guard.split_guard", refused), \
                 patch("taskonaut.deployment.deployment_bootstrap.installation_lock", refused), \
                 patch("taskonaut.deployment.deployment_checks.validate"), \
                 self.assertRaises(InstallationError):
                await amend_operating_grant(fixture.args, fixture.new_env)
            self.assertEqual(read_state(fixture.env), fixture.state)
            released = []

            @asynccontextmanager
            async def blocked(*args, **kwargs):
                try:
                    await asyncio.Event().wait()
                    yield
                finally:
                    released.append(True)

            with patch("taskonaut.deployment_guard.recorded_upgrade_pause", return_value=pin), \
                 patch("taskonaut.deployment.deployment_bootstrap.installation_lock", blocked), \
                 patch("taskonaut.deployment.deployment_checks.validate"), \
                 self.assertRaisesRegex(InstallationError, "timed out"):
                await amend_operating_grant(fixture.args, fixture.new_env)
            self.assertEqual(released, [True])
            self.assertEqual(read_state(fixture.env), fixture.state)

    def test_operating_budget_loader_rejects_corrupt_history_and_wrong_tail(self):
        previous_budget = operating_budget()
        previous = grant(previous_budget)
        amended_budget = operating_budget(max_input_tokens=524288, request_bytes=131072,
                                          tariffs=OPERATING_TARIFFS)
        amended = grant(amended_budget, predecessor=previous_budget, acceptance="acceptance/DEMO")
        state = {"operating_inference_grant": amended.model_dump(mode="json"),
                 "operating_inference_grant_history": [grant_history_entry(previous)]}
        validate_operating_budget(amended_budget, state)
        self.assertEqual(read_grant_history(state["operating_inference_grant_history"]), [previous])
        tampered = json.loads(json.dumps(state))
        tampered["operating_inference_grant_history"][0]["grant"]["acceptance_reference"] = "tampered"
        with self.assertRaises(InstallationError):
            validate_operating_budget(amended_budget, tampered)
        other_budget = budget(request_bytes=64 * 1024, max_input_tokens=262144)
        wrong_tail = grant(amended_budget, predecessor=other_budget, acceptance="acceptance/wrong-tail")
        with self.assertRaises(InstallationError):
            validate_operating_budget(amended_budget, {
                "operating_inference_grant": wrong_tail.model_dump(mode="json"),
                "operating_inference_grant_history": [grant_history_entry(previous)],
            })
        with self.assertRaises(InstallationError):
            validate_operating_budget(amended_budget, {
                "operating_inference_grant_history": [grant_history_entry(previous)],
            })
        with tempfile.TemporaryDirectory() as directory:
            fixture = operating_amendment_fixture(directory)
            corrupt = {
                **fixture.state,
                "operating_inference_grant": fixture.amended.model_dump(mode="json"),
                "operating_inference_grant_history": [grant_history_entry(fixture.current)],
            }
            corrupt["operating_inference_grant_history"][0]["grant"]["acceptance_reference"] = "tampered"
            with self.assertRaises(InstallationError):
                configuration(fixture.new_env, corrupt)

    def test_amendment_requires_metered_litellm_routes(self):
        from taskonaut.settings import _operating_candidate

        amended_budget = operating_budget(max_input_tokens=524288, request_bytes=131072,
                                          tariffs=OPERATING_TARIFFS)
        amended = grant(amended_budget, predecessor=operating_budget(), acceptance="acceptance/DEMO")
        token = _operating_candidate.set({"operating_inference_grant": amended.model_dump(mode="json")})
        metered = [
            InferenceRoute(alias="deepseek", model="deepseek-chat", transport="litellm"),
            InferenceRoute(alias="gpt-6.1-sol", model="gpt-6.1-sol", transport="litellm"),
            InferenceRoute(alias="gpt-6.1-terra", model="gpt-6.1-terra", transport="litellm"),
            InferenceRoute(alias="gpt-6-luna", model="gpt-6-luna", transport="litellm"),
            InferenceRoute(alias="gpt-6-astra", model="gpt-6-astra", transport="litellm"),
        ]
        settings = {
            "product_mode": "existing", "installation_root": Path("/nonexistent"),
            "database_url": "postgresql://localhost/taskonaut", "inference_budget": amended_budget,
            "default_model": "gpt-6.1-sol",
        }
        try:
            Settings(_env_file=None, model_routes=metered, **settings)
            subscription = [
                metered[0],
                InferenceRoute(alias="gpt-6.1-sol", model="gpt-6.1-sol",
                               transport="openai_subscription", account="owner"),
                *metered[2:],
            ]
            with self.assertRaises(ValueError):
                Settings(_env_file=None, model_routes=subscription, **settings)
            with self.assertRaises(ValueError):
                Settings(_env_file=None, model_routes=metered[:1],
                         **{**settings, "default_model": "deepseek"})
        finally:
            _operating_candidate.reset(token)


class BudgetWireTests(unittest.TestCase):
    def test_operating_grant_requires_conservative_wire_bound_not_predecessor_backfill(self):
        predecessor = budget(request_bytes=262144, max_input_tokens=65536)
        prospective = budget(request_bytes=262144, max_input_tokens=1048576, output_limit=1024,
                             max_cost_usd=Decimal(10), since=datetime.now(UTC) - timedelta(seconds=1))
        evidence = {"version": 1, "grant_id": "grant", "owner_reference": "owner", "acceptance_reference": "acceptance",
                    "budget": prospective, "budget_digest": prospective.digest, "predecessor_budget": predecessor,
                    "predecessor_digest": predecessor.digest, "predecessor_configuration_sha256": "a" * 64,
                    "source_state_sha256": "b" * 64, "source_revision": "a" * 40, "target_revision": "b" * 40}
        self.assertEqual(OperatingInferenceGrant.model_validate(evidence).predecessor_budget, predecessor)
        too_small = prospective.model_copy(update={"max_input_tokens": 65536})
        with self.assertRaises(ValueError):
            OperatingInferenceGrant.model_validate({**evidence, "budget": too_small, "budget_digest": too_small.digest})

    def wire(self, **changes):
        return {
            "model": "test-model",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "QA"}]}],
            "max_output_tokens": 100,
            "num_retries": 0,
            "disable_fallbacks": True,
            **changes,
        }

    def test_reservation_covers_the_whole_quoted_request(self):
        self.assertEqual(budget().reservation("test"), Decimal("0.000612"))
        self.assertIsNone(budget().reservation("other"))

    def test_missing_or_oversized_output_ceiling_is_refused(self):
        policy = budget()
        policy.validate_wire("test", self.wire())
        for change in ({"max_output_tokens": None}, {"max_output_tokens": 101}, {"max_output_tokens": True}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                policy.validate_wire("test", self.wire(**change))

    def test_gateway_retries_and_fallbacks_are_not_reserved(self):
        policy = budget()
        for change in ({"num_retries": 1}, {"disable_fallbacks": False}, {"num_retries": None}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                policy.validate_wire("test", self.wire(**change))

    def test_standing_budget_does_not_cap_response_request_bytes(self):
        policy = budget()
        huge = self.wire(input=[{"role": "user", "content": [
            {"type": "input_text", "text": "x" * (256 * 1024)}]}])
        policy.validate_wire("test", huge)
        without_bound = InferenceBudget.model_validate({
            "output_limit": 100, "max_input_tokens": 1024,
            "max_cost_usd": Decimal("0.001"),
            "tariffs": ({"alias": "test", "input_usd_per_million": Decimal("0.5"),
                         "output_usd_per_million": Decimal(1)},),
        })
        self.assertIsNone(without_bound.request_bytes)
        without_bound.validate_wire("test", huge)

    def test_request_without_a_tariff_is_refused(self):
        with self.assertRaises(ValueError):
            budget().validate_wire("unpriced", self.wire())

    def test_digest_binds_the_tariff_and_ceiling(self):
        policy = budget()
        self.assertNotEqual(policy.digest, budget(output_limit=99).digest)
        self.assertNotEqual(policy.digest, budget(
            tariffs=({"alias": "test", "input_usd_per_million": Decimal("0.6"),
                      "output_usd_per_million": Decimal(1)},),
        ).digest)

    def test_since_cannot_be_a_future_reset(self):
        with self.assertRaises(ValueError):
            budget(since=datetime.now(UTC) + timedelta(hours=1))

    def test_output_limit_remains_hard_capped(self):
        self.assertEqual(budget(output_limit=8192).output_limit, 8192)
        with self.assertRaises(ValueError):
            budget(output_limit=8193)


class AdmissionSession(AsyncSession):
    async def get(self, entity, ident, **kwargs):
        if entity is Turn:
            return self.info.get("turns", {}).get(ident) or SimpleNamespace(
                id=ident, status="running", actor_id="actor", session_id="session",
                created_at=datetime.now(UTC).isoformat(), parent_turn=None,
            )
        if entity is User:
            return SimpleNamespace(id="actor", role="member", enabled=True)
        if entity is AgentGraphAdmission:
            return self.info.get("graph_admissions", {}).get(ident)
        return await super().get(entity, ident, **kwargs)

    async def scalar(self, statement, *args, **kwargs):
        if statement.column_descriptions and statement.column_descriptions[0].get("entity") is Session:
            return SimpleNamespace(id="session", deleted=False, status="running", active_turn=self.info["turn"],
                                   visibility="shared")
        return await super().scalar(statement, *args, **kwargs)

    async def refresh(self, instance, *args, **kwargs):
        if not isinstance(instance, SimpleNamespace):
            await super().refresh(instance, *args, **kwargs)


class BudgetAdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")

        @event.listens_for(self.engine.sync_engine, "connect")
        def functions(connection, _record):
            connection.create_function("hashtextextended", 2, lambda _text, _seed: 1)
            connection.create_function("pg_advisory_xact_lock", 1, lambda _key: 1)

        async with self.engine.begin() as conn:
            for table in (Turn.__table__, AgentGraphAdmission.__table__, ProductInferenceRequest.__table__,
                          InferenceUsage.__table__):
                await conn.run_sync(table.create)
        self.sessions = async_sessionmaker(self.engine, class_=AdmissionSession, expire_on_commit=False,
                                           info={"turn": "turn"})
        self.policy = budget()
        self.database = SimpleNamespace(
            sessions=self.sessions,
            settings=SimpleNamespace(inference_acceptance=None, inference_budget=self.policy),
            _check_product_turn=AsyncMock(), scope_grants=AsyncMock(return_value=[]),
            acceptance=SimpleNamespace(authorize_reviewer=AsyncMock()),
        )
        self.service = ProductInferenceService(
            self.database, SimpleNamespace(taskonaut_separate_broker=False, max_agent_iterations=0), None,
        )
        self.service.validate_request = lambda request, capture: ("gateway", "key")
        self.service.model_route = lambda scope: SimpleNamespace(
            alias="test", model="test", transport="litellm", protocol="responses", decision_bound=None,
            authorize=lambda role: None,
        )
        self.service.slots = SimpleNamespace(acquire=AsyncMock(return_value=object()),
            release_async=AsyncMock(), ownership=lambda: (1, datetime.now(UTC).isoformat()))
        self.scope = SimpleNamespace(turn_id="turn", session_id="session", actor_id="actor", model="test",
            surface="review", graph=None, grants=[], acceptance_review_id="review",
            product_grant=SimpleNamespace(authority_version="v1"))
        async with self.sessions.begin() as db:
            db.add(Turn(id="turn", session_id="session", actor_id="actor", request_key="turn",
                        request_fingerprint="f", prompt="fixture", model="test", status="running",
                        workflow_id="turn"))

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def admit(self, identity, model="test"):
        activity = InferenceActivity(self.database, self.scope, identity, logical_identity=identity)
        request = httpx.Request("POST", "https://example.invalid/responses", json={"model": model})
        capture = activity.capture(request)
        return await self.service.admit(request, capture)

    async def fallback_dispatch(self, status, body, *, cap="0.01", declared_length=None,
                                alternate_refuses=False, enabled=True):
        """Exercise the real broker and transport with graph authority stubbed."""
        from opentelemetry import trace

        from taskonaut.agent_graph_contracts import AgentNode

        routes = (
            InferenceRoute(alias="test", model="primary-model", transport="litellm"),
            InferenceRoute(alias="alternate", model="alternate-model", transport="litellm"),
        )
        self.policy = budget(max_cost_usd=Decimal(cap), tariffs=(
            {"alias": "test", "input_usd_per_million": Decimal("0.5"), "output_usd_per_million": Decimal(1)},
            {"alias": "alternate", "input_usd_per_million": Decimal(1), "output_usd_per_million": Decimal(2)},
        ))
        settings = self.database.settings
        settings.inference_budget = self.policy
        settings.product_mode = "existing"
        settings.model_timeout_seconds = 5
        settings.postgres_url = None
        settings.route_for = lambda alias: next(route for route in routes if route.alias == alias)
        self.database.product_inference = self.service
        self.database.tracer = trace.get_tracer(__name__)
        self.database.authorize_scope = AsyncMock()
        node = AgentNode.model_construct(fallback_model="alternate" if enabled else None)
        self.database.graphs = SimpleNamespace(
            admit_inference=AsyncMock(return_value=None), authorize=AsyncMock(return_value=node),
            remaining_seconds=AsyncMock(return_value=60),
        )
        self.service.model_route = lambda scope, alias=None: settings.route_for(alias or scope.model)
        self.service.verify_gateway_model = AsyncMock()
        self.scope.graph = SimpleNamespace(
            run_id="turn", visit=1, node_id="agent", graph=SimpleNamespace(revision=1),
            manifest_digest="manifest", policy_digest="policy", selection=None,
        )
        self.scope.authority_id = None
        self.scope.root_run_id = "turn"
        sent = []

        class FakeTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                sent.append(json.loads(request.content))
                content = body if len(sent) == 1 or alternate_refuses else b'{"id":"answer"}'
                return httpx.Response(
                    status if len(sent) == 1 or alternate_refuses else 200,
                    headers={"content-type": "application/json",
                             "content-length": str((declared_length if declared_length is not None else len(content))
                                                   if len(sent) == 1 else len(content))},
                    stream=httpx.ByteStream(content), request=request,
                )

        transport = InferenceUsageTransport(FakeTransport(), route=routes[0], settings=settings)

        async def dispatch():
            activity = InferenceActivity(self.database, self.scope, "activity", logical_identity="logical")
            token = INFERENCE_ACTIVITY.set(activity)
            try:
                response = await transport.handle_async_request(httpx.Request(
                    "POST", "https://example.invalid/responses",
                    json={"model": "primary-model", "max_output_tokens": 100,
                          "num_retries": 0, "disable_fallbacks": True},
                ))
                await response.aread()
                await response.aclose()
                return response
            finally:
                INFERENCE_ACTIVITY.reset(token)

        return sent, dispatch

    async def test_fallback_dispatches_once_with_distinct_reserved_rows(self):
        cases = (
            (402, {"type": "invalid_request_error", "code": "402"}),
            (429, {"type": "rate_limit_error", "code": "insufficient_quota"}),
            (503, {"type": "service_unavailable_error", "code": "server_is_overloaded"}),
        )
        for index, (status, error) in enumerate(cases):
            with self.subTest(status=status):
                # Each case has an independent logical activity and ledger.
                if index:
                    await self.asyncTearDown()
                    await self.asyncSetUp()
                sent, dispatch = await self.fallback_dispatch(
                    status, json.dumps({"error": error}).encode())
                response = await dispatch()
                self.assertEqual(response.status_code, 200)
                self.assertEqual([item["model"] for item in sent], ["primary-model", "alternate-model"])
                for item in sent:
                    self.assertEqual((item["num_retries"], item["disable_fallbacks"]), (0, True))
                async with self.sessions() as db:
                    rows = (await db.execute(select(ProductInferenceRequest))).scalars().all()
                    usage = (await db.execute(select(InferenceUsage))).scalars().all()
                self.assertEqual({row.model for row in rows}, {"test", "alternate"})
                self.assertEqual({row.model for row in usage}, {"test", "alternate"})
                self.assertEqual(len({row.request_key for row in rows}), 2)
                self.assertEqual({row.request_key for row in rows}, {row.request_key for row in usage})
                primary = next(row for row in rows if row.model == "test")
                self.assertEqual(primary.status, "failed")
                self.assertIsNotNone(primary.finished_at)
                self.assertEqual({row.model: Decimal(row.reserved_usd) for row in rows},
                                 {alias: self.policy.reservation(alias) for alias in ("test", "alternate")})
                self.assertEqual({(row.graph_node_id, row.graph_visit) for row in usage}, {("agent", 1)})
                with self.assertRaises(InferenceAdmissionError):
                    await dispatch()
                self.assertEqual(len(sent), 2)

    async def test_unconfigured_fallback_keeps_the_primary_error(self):
        body = b'{"error":{"type":"invalid_request_error","code":"402"}}'
        sent, dispatch = await self.fallback_dispatch(402, body, enabled=False)
        response = await dispatch()
        self.assertEqual((response.status_code, response.content), (402, body))
        self.assertEqual([item["model"] for item in sent], ["primary-model"])

    async def test_fallback_refusal_does_not_dispatch_a_third_request(self):
        body = b'{"error":{"type":"payment_required","code":"402"}}'
        sent, dispatch = await self.fallback_dispatch(402, body, alternate_refuses=True)
        self.assertEqual((await dispatch()).status_code, 402)
        self.assertEqual([item["model"] for item in sent], ["primary-model", "alternate-model"])
        async with self.sessions() as db:
            self.assertEqual(len((await db.execute(select(ProductInferenceRequest))).scalars().all()), 2)

    async def test_fallback_refuses_unknown_partial_and_insufficient_budget(self):
        cases = (
            (503, b'{"error":{"code":"503"}}', None, "0.01", False),
            (503, b'{"error":{"type":"service_unavailable_error","code":"503"}}', None, "0.01", False),
            (429, b'{"error":{"code":"429"}}', None, "0.01", False),
            (429, b'{"error":{"type":"budget_exceeded","code":"429"}}', None, "0.01", False),
            (402, b'{"error":', 40, "0.01", False),
            (402, b'{"error":{"type":"payment_required","code":"402"}}', None, "0.001", True),
        )
        for index, (status, body, length, cap, denied) in enumerate(cases):
            with self.subTest(index=index):
                if index:
                    await self.asyncTearDown()
                    await self.asyncSetUp()
                sent, dispatch = await self.fallback_dispatch(status, body, cap=cap, declared_length=length)
                if denied:
                    with self.assertRaises(InferenceAdmissionError):
                        await dispatch()
                else:
                    self.assertEqual((await dispatch()).status_code, status)
                self.assertEqual([item["model"] for item in sent], ["primary-model"])
                async with self.sessions() as db:
                    self.assertEqual(len((await db.execute(select(ProductInferenceRequest))).scalars().all()), 1)

    async def test_unsettled_and_failed_requests_keep_their_reservation(self):
        first = await self.admit("0")
        await first.close()
        # The first worst-case reservation already consumes most of the cap.
        with self.assertRaises(InferenceAdmissionError):
            await self.admit("1")
        async with self.sessions() as db:
            self.assertEqual(len((await db.execute(select(ProductInferenceRequest))).scalars().all()), 1)
        async with self.sessions.begin() as db:
            row = await db.scalar(select(ProductInferenceRequest))
            row.status, row.cost_usd = "failed", None
        # A failed request without a receipt is not a refund.
        with self.assertRaises(InferenceAdmissionError):
            await self.admit("2")

    async def test_standing_budget_denial_carries_typed_basis(self):
        first = await self.admit("basis-0")
        await first.close()
        with self.assertRaises(InferenceAdmissionError) as caught:
            await self.admit("basis-1")
        self.assertEqual(caught.exception.basis, "standing_budget")

    async def test_broker_basis_crosses_worker_split(self):
        class DeniedBroker(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                return httpx.Response(
                    409, request=request,
                    headers={
                        "x-taskonaut-inference-denied": "1",
                        "x-taskonaut-inference-basis": "standing_budget",
                    },
                )

        self.database.product_inference = SimpleNamespace(
            remote=True, proxy_request=lambda request, capture: request,
        )
        activity = InferenceActivity(self.database, self.scope, "split", logical_identity="split")
        token = INFERENCE_ACTIVITY.set(activity)
        try:
            response = await InferenceUsageTransport(
                DeniedBroker(), require_admission=True,
            ).handle_async_request(httpx.Request(
                "POST", "https://example.invalid/responses", json={"model": "test"},
            ))
        finally:
            INFERENCE_ACTIVITY.reset(token)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(activity.admission_error.basis, "standing_budget")

    async def test_broker_basis_header_is_coerced_to_a_known_category(self):
        class DeniedBroker(httpx.AsyncBaseTransport):
            def __init__(self, basis):
                self.basis = basis

            async def handle_async_request(self, request):
                return httpx.Response(
                    409, request=request,
                    headers={
                        "x-taskonaut-inference-denied": "1",
                        "x-taskonaut-inference-basis": self.basis,
                    },
                )

        self.database.product_inference = SimpleNamespace(
            remote=True, proxy_request=lambda request, capture: request,
        )
        for header, expected in (
            ("graph_model_steps", "graph_model_steps"),
            ("prior_dispatch", "prior_dispatch"),
            ("provider_quota", "other"),
        ):
            with self.subTest(header=header):
                activity = InferenceActivity(self.database, self.scope, "split", logical_identity="split")
                token = INFERENCE_ACTIVITY.set(activity)
                try:
                    response = await InferenceUsageTransport(
                        DeniedBroker(header), require_admission=True,
                    ).handle_async_request(httpx.Request(
                        "POST", "https://example.invalid/responses", json={"model": "test"},
                    ))
                finally:
                    INFERENCE_ACTIVITY.reset(token)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(activity.admission_error.basis, expected)

    async def test_graph_allowance_refusal_keeps_its_finite_basis(self):
        from taskonaut.agent_graph_service import GraphBudgetExceeded

        self.database.graphs = SimpleNamespace(
            admit_inference=AsyncMock(side_effect=[
                GraphBudgetExceeded(
                    "The finite graph dispatch allowance is exhausted.", resource="model_steps",
                ),
                GraphBudgetExceeded("The finite graph deadline is exhausted."),
            ]),
            exhaust=AsyncMock(),
        )
        self.scope.graph = SimpleNamespace(
            run_id="turn", invocation_id=None, visit=1, manifest_digest="b" * 64,
            graph=SimpleNamespace(revision=1), node_id="node", policy_digest="c" * 64,
            selection=None,
        )
        self.scope.authority_id = None
        for identity, basis in (("graph-refused", "graph_model_steps"), ("graph-other", "other")):
            with self.subTest(basis=basis), self.assertRaises(InferenceAdmissionError) as caught:
                await self.admit(identity)
            self.assertEqual(caught.exception.basis, basis)
        self.assertEqual(self.database.graphs.exhaust.await_count, 2)

    async def test_amended_budget_keeps_failed_reservation_and_refuses_second_worst_case(self):
        amended_budget = operating_budget(max_input_tokens=524288, request_bytes=131072,
                                          tariffs=OPERATING_TARIFFS)
        self.database.settings.inference_budget = amended_budget
        async with self.sessions.begin() as db:
            db.add(ProductInferenceRequest(
                id="failed", request_key="failed", logical_key="failed", session_id="session",
                turn_id="turn", actor_id="actor", authority_version="v1", model="deepseek",
                gateway_scope="g", key_hash="k", status="failed",
                created_at=datetime.now(UTC).isoformat(), reserved_usd="0.3158016",
                budget_digest=operating_budget(tariffs=OPERATING_PREDECESSOR_TARIFFS).digest,
                owner_pid=1, owner_started=datetime.now(UTC).isoformat(),
            ))
        async with self.sessions() as db:
            standing = await read_standing_budget(db, amended_budget)
            self.assertEqual(standing.committed_usd, Decimal("0.3158016"))
            self.assertEqual(standing.remaining_usd, Decimal("9.6841984"))
            self.assertFalse(standing.admission_blocked)
        first = await self.admit("astra-one", model="gpt-6-astra")
        await first.close()
        async with self.sessions() as db:
            standing = await read_standing_budget(db, amended_budget)
            self.assertEqual(standing.committed_usd, Decimal("5.6098816"))
            self.assertEqual(standing.remaining_usd, Decimal("4.3901184"))
            self.assertFalse(standing.admission_blocked)  # Luna still fits; Astra does not.
        with self.assertRaisesRegex(InferenceAdmissionError, "exhausted"):
            await self.admit("astra-two", model="gpt-6-astra")
        async with self.sessions() as db:
            rows = (await db.execute(select(ProductInferenceRequest))).scalars().all()
            self.assertEqual(len(rows), 2)

    async def test_replay_barrier_is_independent_of_budget_digest(self):
        first = await self.admit("same-activity")
        await first.close()
        self.database.settings.inference_budget = budget(max_cost_usd=Decimal("0.01"))
        with self.assertRaisesRegex(InferenceAdmissionError, "already dispatched"):
            await self.admit("same-activity")

    async def test_unknown_dispatched_history_blocks_admission(self):
        first = await self.admit("0")
        await first.close()
        async with self.sessions.begin() as db:
            row = await db.scalar(select(ProductInferenceRequest))
            row.status, row.reserved_usd, row.cost_usd = "failed", None, None
        with self.assertRaises(InferenceAdmissionError):
            await self.admit("1")
        async with self.sessions() as db:
            self.assertEqual(len((await db.execute(select(ProductInferenceRequest))).scalars().all()), 1)

    async def test_scoped_budget_rejects_capture_before_start(self):
        self.database.settings.inference_budget = budget(since=datetime.now(UTC) - timedelta(minutes=1))
        activity = InferenceActivity(self.database, self.scope, "cutover", logical_identity="cutover")
        request = httpx.Request("POST", "https://example.invalid/responses", json={"model": "test"})
        capture = activity.capture(request)
        capture.values["created_at"] = (datetime.now(UTC) - timedelta(minutes=2)).isoformat()
        with self.assertRaises(InferenceAdmissionError):
            await self.service.admit(request, capture)

    async def test_scoped_budget_rejects_old_turn_and_inherited_root(self):
        start = datetime.now(UTC) - timedelta(minutes=1)
        self.database.settings.inference_budget = budget(since=start)
        old = (start - timedelta(seconds=1)).isoformat()
        recent = datetime.now(UTC).isoformat()
        turn = SimpleNamespace(id="turn", status="running", actor_id="actor", session_id="session",
                               created_at=old, parent_turn=None)
        root = SimpleNamespace(id="root", created_at=old, parent_turn=None)
        self.sessions.kw["info"]["turns"] = {"turn": turn, "root": root}
        with self.assertRaisesRegex(InferenceAdmissionError, "predates"):
            await self.admit("old-turn")
        turn.created_at, turn.parent_turn = recent, "root"
        with self.assertRaisesRegex(InferenceAdmissionError, "predates"):
            await self.admit("old-parent")
        turn.parent_turn = None
        self.sessions.kw["info"]["graph_admissions"] = {"turn": SimpleNamespace(root_turn_id="root")}
        with self.assertRaisesRegex(InferenceAdmissionError, "predates"):
            await self.admit("old-graph-root")
        self.sessions.kw["info"]["graph_admissions"] = {}
        admitted = await self.admit("new-turn-old-session")
        await admitted.close()

    async def test_subscription_unknown_does_not_block_metered_admission(self):
        first = await self.admit("subscription")
        await first.close()
        scope = hashlib.sha256(SUBSCRIPTION_BASE.encode()).hexdigest()
        async with self.sessions.begin() as db:
            row = await db.scalar(select(ProductInferenceRequest))
            usage = await db.get(InferenceUsage, row.request_key)
            row.gateway_scope, row.status, row.reserved_usd = scope, "completed", None
            usage.provider, usage.provider_scope = "openai_subscription", scope
        async with self.sessions() as db:
            projection = await read_standing_budget(db, self.policy)
            self.assertEqual(projection.coverage, "complete")
            self.assertEqual(projection.excluded_subscription_requests, 1)
        second = await self.admit("metered")
        await second.close()
        async with self.sessions() as db:
            row = await db.scalar(select(ProductInferenceRequest).where(ProductInferenceRequest.gateway_scope == scope))
            self.assertIsNone(row.cost_usd)
            self.assertIsNone(row.reserved_usd)

    async def test_subscription_evidence_must_match_the_exact_attempt(self):
        first = await self.admit("subscription")
        await first.close()
        scope = hashlib.sha256(SUBSCRIPTION_BASE.encode()).hexdigest()
        async with self.sessions.begin() as db:
            row = await db.scalar(select(ProductInferenceRequest))
            usage = await db.get(InferenceUsage, row.request_key)
            row.gateway_scope, row.reserved_usd = scope, None
            usage.provider, usage.provider_scope = "openai_subscription", scope
            for field in ("id", "request_key", "session_id", "turn_id", "actor_id", "model",
                          "provider", "provider_scope"):
                original = getattr(usage, field)
                setattr(usage, field, "mismatch")
                projection = await read_standing_budget(db, self.policy)
                self.assertEqual((projection.coverage, projection.excluded_subscription_requests),
                                 ("incomplete", 0), field)
                setattr(usage, field, original)
            row.gateway_scope = "mismatch"
            projection = await read_standing_budget(db, self.policy)
            self.assertEqual((projection.coverage, projection.excluded_subscription_requests), ("incomplete", 0))
            row.gateway_scope = scope
            await db.delete(usage)
            projection = await read_standing_budget(db, self.policy)
            self.assertEqual((projection.coverage, projection.excluded_subscription_requests), ("incomplete", 0))
        with self.assertRaisesRegex(InferenceAdmissionError, "incomplete coverage"):
            await self.admit("metered")

    async def test_subscription_exclusion_preserves_metered_cap_and_history_scope(self):
        first = await self.admit("subscription")
        await first.close()
        scope = hashlib.sha256(SUBSCRIPTION_BASE.encode()).hexdigest()
        async with self.sessions.begin() as db:
            row = await db.scalar(select(ProductInferenceRequest))
            usage = await db.get(InferenceUsage, row.request_key)
            row.gateway_scope, row.reserved_usd = scope, None
            usage.provider, usage.provider_scope = "openai_subscription", scope
        second = await self.admit("metered")
        await second.close()
        async with self.sessions.begin() as db:
            row = await db.scalar(select(ProductInferenceRequest).where(ProductInferenceRequest.gateway_scope != scope))
            row.gateway_scope, row.key_hash = "rotated-gateway", "rotated-key"
            projection = await read_standing_budget(db, self.policy)
            self.assertEqual(projection.cost_basis, "metered_api")
            self.assertEqual(projection.open_reservations_usd, Decimal("0.000612"))
            self.assertEqual(projection.excluded_subscription_requests, 1)
            row.cost_usd, row.cost_source = "0.001", "gateway"
            projection = await read_standing_budget(db, self.policy)
            self.assertTrue(projection.exhausted)
            self.assertEqual(projection.settled_usd, Decimal("0.001"))
            row.created_at = (datetime.now(UTC) - timedelta(days=2)).isoformat()
            scoped = await read_standing_budget(db, budget(since=datetime.now(UTC) - timedelta(days=1)))
            self.assertEqual(scoped.committed_usd, Decimal(0))
            self.assertEqual(scoped.excluded_subscription_requests, 1)
        with self.assertRaisesRegex(InferenceAdmissionError, "exhausted"):
            await self.admit("third")

    async def test_incomplete_coverage_refuses_before_transport_or_new_usage(self):
        first = await self.admit("0")
        await first.close()
        async with self.sessions.begin() as db:
            row = await db.scalar(select(ProductInferenceRequest))
            row.status, row.reserved_usd, row.cost_usd = "failed", None, None
        self.database.settings.product_mode = "existing"
        self.database.product_inference = self.service

        class CountingTransport(httpx.AsyncBaseTransport):
            calls = 0

            async def handle_async_request(self, request):
                self.calls += 1
                return httpx.Response(200, request=request)

        underlying = CountingTransport()
        transport = InferenceUsageTransport(underlying, require_admission=True)
        activity = InferenceActivity(self.database, self.scope, "next", logical_identity="next")
        token = INFERENCE_ACTIVITY.set(activity)
        try:
            with self.assertRaisesRegex(InferenceAdmissionError, "incomplete coverage") as caught:
                await transport.handle_async_request(httpx.Request(
                    "POST", "https://example.invalid/responses", json={"model": "test"},
                ))
        finally:
            INFERENCE_ACTIVITY.reset(token)
        self.assertEqual(caught.exception.basis, "incomplete_coverage")
        self.assertEqual(underlying.calls, 0)
        async with self.sessions() as db:
            self.assertEqual(len((await db.execute(select(ProductInferenceRequest))).scalars().all()), 1)
            self.assertEqual(len((await db.execute(select(InferenceUsage))).scalars().all()), 1)

    async def test_settled_receipt_replaces_the_reservation(self):
        first = await self.admit("0")
        await first.close()
        async with self.sessions.begin() as db:
            row = await db.scalar(select(ProductInferenceRequest))
            row.cost_usd, row.cost_source, row.status = "0.0002", "gateway", "completed"
        second = await self.admit("1")
        await second.close()
        async with self.sessions.begin() as db:
            rows = (await db.execute(select(ProductInferenceRequest))).scalars().all()
        self.assertEqual([row.reserved_usd for row in rows], ["0.000612", "0.000612"])
        self.assertEqual([row.budget_digest for row in rows], [self.policy.digest] * 2)

    async def test_projection_requires_valid_amount_and_provenance(self):
        first = await self.admit("0")
        await first.close()
        async with self.sessions.begin() as db:
            row = await db.scalar(select(ProductInferenceRequest))
            row.status, row.cost_usd, row.cost_source = "failed", "0.0001", None
            projection = await read_standing_budget(db, self.policy)
            self.assertEqual(projection.open_reservations_usd, Decimal("0.000612"))
            row.cost_source = "gateway"
            projection = await read_standing_budget(db, self.policy)
            self.assertEqual(projection.settled_usd, Decimal("0.0001"))
            row.cost_usd = "NaN"
            projection = await read_standing_budget(db, self.policy)
            self.assertEqual(projection.open_reservations_usd, Decimal("0.000612"))
            row.cost_usd, row.cost_source, row.reserved_usd = "0", "   ", "0"
            projection = await read_standing_budget(db, self.policy)
            self.assertEqual(projection.coverage, "incomplete")
            self.assertIsNone(projection.remaining_usd)
            row.cost_usd, row.cost_source = None, None
            projection = await read_standing_budget(db, self.policy)
            self.assertEqual(projection.coverage, "incomplete")
            row.cost_usd, row.cost_source, row.reserved_usd = "0", "  ", "0.000612"
            projection = await read_standing_budget(db, self.policy)
            self.assertEqual(projection.open_reservations_usd, Decimal("0.000612"))
            row.reserved_usd = "0"
            row.cost_source = "gateway"
            projection = await read_standing_budget(db, self.policy)
            self.assertEqual(projection.coverage, "complete")
            self.assertEqual(projection.settled_usd, Decimal(0))
            row.cost_usd, row.cost_source = "NaN", "gateway"
            row.reserved_usd = "-1"
            projection = await read_standing_budget(db, self.policy)
            self.assertEqual(projection.coverage, "incomplete")
            self.assertIsNone(projection.remaining_usd)
            row.status = "not_dispatched"
            projection = await read_standing_budget(db, self.policy)
            self.assertEqual(projection.committed_usd, Decimal(0))

    async def test_since_scopes_all_ledger_rows_not_gateway_or_key(self):
        first = await self.admit("0")
        await first.close()
        async with self.sessions.begin() as db:
            row = await db.scalar(select(ProductInferenceRequest))
            row.gateway_scope, row.key_hash = "other", "other"
            row.created_at = (datetime.now(UTC) - timedelta(days=2)).isoformat()
            self.assertEqual((await read_standing_budget(db, self.policy)).committed_usd, Decimal("0.000612"))
            scoped = budget(since=datetime.now(UTC) - timedelta(days=1))
            self.assertEqual((await read_standing_budget(db, scoped)).committed_usd, Decimal(0))

    async def test_whole_second_cutover_includes_fractional_timestamp(self):
        first = await self.admit("0")
        await first.close()
        start = (datetime.now(UTC) - timedelta(minutes=1)).replace(microsecond=0)
        async with self.sessions.begin() as db:
            row = await db.scalar(select(ProductInferenceRequest))
            for offset, expected in ((-1, Decimal(0)), (0, Decimal("0.000612")),
                                     (1, Decimal("0.000612"))):
                with self.subTest(offset=offset):
                    row.created_at = (start + timedelta(microseconds=offset)).isoformat()
                    projection = await read_standing_budget(db, budget(since=start))
                    self.assertEqual(projection.open_reservations_usd, expected)
            for invalid in ("invalid", "2020-01-01T00:00:00"):
                row.created_at = invalid
                projection = await read_standing_budget(db, budget(since=start))
                self.assertEqual(projection.coverage, "incomplete")
                self.assertEqual(projection.unknown_dispatched_count, 1)


class BudgetRequestGuardTests(unittest.IsolatedAsyncioTestCase):
    """validate_request refuses the wire before any gateway I/O."""

    def setUp(self):
        self.policy = budget()
        self.settings = SimpleNamespace(
            product_mode="existing", inference_acceptance=None, inference_budget=self.policy,
            model_routes=(InferenceRoute(alias="test", model="test-model", transport="litellm"),),
            models=["test"],
        )
        self.settings.route_for = lambda alias: next(
            route for route in self.settings.model_routes if route.alias == alias
        )
        self.service = ProductInferenceService(
            SimpleNamespace(settings=self.settings),
            SimpleNamespace(taskonaut_timeout_seconds=1, taskonaut_separate_broker=False, taskonaut_runtime_role="standalone",
                            litellm_api_base="https://llm.example/v1", litellm_api_key="secret",
                            max_concurrent_model_requests=1), None,
        )
        self.service.started = True
        self.service.slots = SimpleNamespace(capacity=1)
        self.service.scope = lambda: ("gateway", "key")

    def capture(self, model="test"):
        activity = SimpleNamespace(scope=SimpleNamespace(surface="task", model=model),
                                   acceptance_policy_verified=False, budget_verified=False, fallback=None)
        return SimpleNamespace(activity=activity, values={"model": model},
                               budget_digest=self.policy.digest, acceptance_policy_digest=None)

    def request(self, **body):
        return httpx.Request("POST", "https://llm.example/v1/responses", json={
            "model": "test-model", "max_output_tokens": 100, "num_retries": 0,
            "disable_fallbacks": True, **body,
        }, headers={"authorization": "Bearer secret"})

    def test_budgeted_request_is_admitted(self):
        self.assertEqual(self.service.validate_request(self.request(), self.capture()), ("gateway", "key"))

    async def test_upstream_context_preserves_route_and_verified_budget(self):
        scope = SimpleNamespace(surface="task", model="test", session_id="session",
                                turn_id="turn", actor_id="actor", graph=None)
        activity = InferenceActivity(self.service.database, scope, "request-context",
                                     budget_digest=self.policy.digest, budget_verified=True)
        token = INFERENCE_ACTIVITY.set(activity)
        try:
            async with httpx.AsyncClient() as client:
                request = self.service.upstream_request(client, "responses", self.request().content, scope)
        finally:
            INFERENCE_ACTIVITY.reset(token)
        capture = activity.capture(request)
        self.assertEqual(capture.values["model"], "test")
        self.assertEqual(capture.budget_digest, self.policy.digest)
        self.assertEqual(request.content, self.request().content)
        self.assertEqual(self.service.validate_request(request, capture), ("gateway", "key"))

    def test_changed_or_missing_verified_context_is_refused(self):
        capture = self.capture()
        capture.activity.acceptance_policy_verified = True
        capture.activity.budget_verified = True
        expected = {"taskonaut_route": self.settings.route_for("test"),
                    "taskonaut_acceptance_policy_digest": None,
                    "taskonaut_budget_digest": self.policy.digest}
        request = self.request()
        request.extensions.update(expected)
        self.assertEqual(self.service.validate_request(request, capture), ("gateway", "key"))
        for key in ("taskonaut_acceptance_policy_digest", "taskonaut_budget_digest"):
            for missing in (False, True):
                with self.subTest(key=key, missing=missing):
                    changed = dict(expected)
                    if missing:
                        del changed[key]
                    else:
                        changed[key] = "changed"
                    request = self.request()
                    request.extensions.update(changed)
                    with self.assertRaises(InferenceAdmissionError):
                        self.service.validate_request(request, capture)
        request = self.request()
        request.extensions.update(expected)
        request.extensions["taskonaut_route"] = InferenceRoute(
            alias="test", model="different-model", transport="litellm")
        with self.assertRaises(InferenceAdmissionError):
            self.service.validate_request(request, capture)

    def test_wire_ceiling_and_retries_are_refused(self):
        for body in ({"max_output_tokens": 101}, {"num_retries": 1}, {"disable_fallbacks": False}):
            with self.subTest(body=body), self.assertRaises(InferenceAdmissionError):
                self.service.validate_request(self.request(**body), self.capture())

    async def test_non_text_denial_precedes_admission_and_keeps_other_denials_generic(self):
        from temporalio.exceptions import ApplicationError

        from taskonaut.product_continuation_errors import (
            INFERENCE_NON_TEXT_INPUT_MESSAGE,
            admission_error_type,
            public_inference_message,
        )
        from taskonaut.product_inference_routes import _denied

        self.service.slots.acquire = AsyncMock()
        request = self.request(input=[{"role": "user", "content": [
            {"type": "input_image", "image_url": "data:image/png;base64,c3ludGhldGlj"},
        ]}])
        with self.assertRaises(InferenceAdmissionError) as caught:
            await self.service.admit(request, self.capture())
        self.service.slots.acquire.assert_not_awaited()
        denial = _denied(caught.exception)
        self.assertEqual(denial.headers["x-taskonaut-inference-basis"], "non_text_input")

        class Broker(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                return httpx.Response(409, headers=dict(denial.headers), request=request)

        database = SimpleNamespace(settings=self.settings, product_inference=SimpleNamespace(
            remote=True, proxy_request=lambda request, capture: request,
        ))
        scope = SimpleNamespace(turn_id="turn", session_id="session", actor_id="actor", model="test",
                                surface="task", graph=None)
        activity = InferenceActivity(database, scope, "split", logical_identity="split")
        token = INFERENCE_ACTIVITY.set(activity)
        try:
            await InferenceUsageTransport(Broker(), require_admission=True).handle_async_request(
                httpx.Request("POST", "https://example.invalid/responses", json={"model": "test"})
            )
        finally:
            INFERENCE_ACTIVITY.reset(token)
        self.assertEqual(activity.admission_error.basis, "non_text_input")
        error = ApplicationError("sanitized", type=admission_error_type(activity.admission_error.basis))
        self.assertEqual(public_inference_message(error), INFERENCE_NON_TEXT_INPUT_MESSAGE)
        with self.assertRaises(InferenceAdmissionError) as unrelated:
            self.service.validate_request(self.request(max_output_tokens=101), self.capture())
        self.assertEqual(unrelated.exception.basis, "other")

    def test_qualification_only_non_text_denial_uses_same_basis(self):
        from test_inference_acceptance import InferenceAcceptanceTests

        policy = InferenceAcceptanceTests().policy(selection={"model": "test", "effort": None})
        self.settings.inference_budget = None
        self.settings.inference_acceptance = policy
        capture = self.capture()
        capture.budget_digest = None
        capture.acceptance_policy_digest = policy.policy_digest
        capture.values["created_at"] = datetime.now(UTC).isoformat()
        request = self.request(input=[{"type": "input_image", "image_url": "data:image/png;base64,c3ludGhldGlj"}])
        with self.assertRaises(InferenceAdmissionError) as caught:
            self.service.validate_request(request, capture)
        self.assertEqual(caught.exception.basis, "non_text_input")

    def test_route_without_a_tariff_is_refused(self):
        capture = self.capture()
        self.service.database.settings = SimpleNamespace(
            **{**vars(self.settings), "inference_budget": budget(
                tariffs=({"alias": "other", "input_usd_per_million": Decimal("0.5"),
                          "output_usd_per_million": Decimal(1)},),
            )},
        )
        capture.budget_digest = self.service.database.settings.inference_budget.digest
        with self.assertRaises(InferenceAdmissionError):
            self.service.validate_request(self.request(), capture)

    async def test_non_openai_alias_uses_gateway_and_requires_its_tariff(self):
        route = InferenceRoute(alias="deepseek", model="vendor/deepseek", transport="litellm")
        self.settings.models = ["deepseek"]
        self.settings.model_routes = (route,)
        self.settings.inference_budget = budget(tariffs=(
            {"alias": "deepseek", "input_usd_per_million": Decimal("0.5"),
             "output_usd_per_million": Decimal(1)},
        ))
        scope = SimpleNamespace(surface="task", model="deepseek", session_id="session",
                                turn_id="turn", actor_id="actor", graph=None)
        activity = InferenceActivity(self.service.database, scope, "request-context")
        async with httpx.AsyncClient() as client:
            request = self.service.upstream_request(client, "responses", self.request(
                model="vendor/deepseek").content, scope)
        capture = activity.capture(request)
        self.assertEqual(str(request.url), "https://llm.example/v1/responses")
        self.assertEqual(capture.values["provider"], "litellm")
        self.assertEqual(self.service.validate_request(request, capture), ("gateway", "key"))
        self.settings.inference_budget = budget()
        capture.budget_digest = self.settings.inference_budget.digest
        with self.assertRaises(InferenceAdmissionError):
            self.service.validate_request(request, capture)

    async def test_untariffed_alias_never_reaches_transport(self):
        route = InferenceRoute(alias="deepseek", model="vendor/deepseek", transport="litellm")
        self.settings.models = ["deepseek"]
        self.settings.model_routes = (route,)
        self.service.database.product_inference = self.service
        scope = SimpleNamespace(surface="task", model="deepseek", session_id="session",
                                turn_id="turn", actor_id="actor", graph=None)
        activity = InferenceActivity(self.service.database, scope, "request-context")
        async def admit(request, capture):
            self.service.validate_request(request, capture)
        self.service.admit = admit
        underlying = AsyncMock(spec=httpx.AsyncBaseTransport)
        transport = InferenceUsageTransport(underlying, route=route, settings=self.settings)
        request = self.request(model="vendor/deepseek")
        token = INFERENCE_ACTIVITY.set(activity)
        try:
            with self.assertRaises(InferenceAdmissionError):
                await transport.handle_async_request(request)
        finally:
            INFERENCE_ACTIVITY.reset(token)
        underlying.handle_async_request.assert_not_awaited()

    async def test_revoked_gateway_model_is_refused_before_paid_dispatch(self):
        route = self.settings.route_for("test")
        self.service.database.product_inference = self.service
        self.service.admit = AsyncMock()
        scope = SimpleNamespace(surface="task", model="test", session_id="session",
                                turn_id="turn", actor_id="actor", graph=None)
        activity = InferenceActivity(self.service.database, scope, "request-context")
        admission = SimpleNamespace(unsent=False, close=AsyncMock())
        capture = SimpleNamespace(admission=admission, values={}, graph_output=None,
                                  finish=AsyncMock(), end_attempt=lambda: None)
        underlying = AsyncMock(spec=httpx.AsyncBaseTransport)
        transport = InferenceUsageTransport(underlying, route=route, settings=self.settings)
        token = INFERENCE_ACTIVITY.set(activity)
        try:
            with patch.object(activity, "capture", return_value=capture), patch(
                "taskonaut.gateway_catalog.fetch_gateway_models", new=AsyncMock(return_value=("other",)),
            ), self.assertRaisesRegex(InferenceAdmissionError, "no longer available"):
                await transport.handle_async_request(self.request())
        finally:
            INFERENCE_ACTIVITY.reset(token)
        self.assertTrue(admission.unsent)
        admission.close.assert_awaited_once()
        underlying.handle_async_request.assert_not_awaited()

    def test_native_subscription_pin_is_not_reinterpreted_as_gateway(self):
        route = InferenceRoute(alias="test", model="test-model", transport="openai_subscription", account="owner")
        self.settings.model_routes = (route,)
        with self.assertRaises(InferenceAdmissionError):
            self.service.validate_request(
                self.request(), self.capture(),
            )

    def test_missing_budget_refuses_instead_of_running_unbounded(self):
        self.service.database.settings = SimpleNamespace(**{**vars(self.settings), "inference_budget": None})
        with self.assertRaises(InferenceAdmissionError):
            self.service.validate_request(self.request(), self.capture())


@unittest.skipUnless(os.environ.get("HAR683_TEST_POSTGRES"), "Disposable PostgreSQL is not configured")
class BudgetPostgresContentionTests(unittest.IsolatedAsyncioTestCase):
    async def test_lock_serializes_reservations(self):
        engine = create_async_engine(os.environ["HAR683_TEST_POSTGRES"])
        try:
            async with engine.begin() as conn:
                await conn.run_sync(lambda sync: ProductInferenceRequest.__table__.create(sync, checkfirst=True))
                await conn.run_sync(lambda sync: InferenceUsage.__table__.create(sync, checkfirst=True))
                await conn.execute(ProductInferenceRequest.__table__.delete().where(
                    ProductInferenceRequest.id.in_(("one", "two"))
                ))
            policy = budget()
            sessions = async_sessionmaker(engine)
            locked = asyncio.Event()
            release = asyncio.Event()

            async def attempt(identity, wait):
                async with sessions.begin() as db:
                    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:scope,0))"),
                                     {"scope": "taskonaut-inference-budget/" + policy.digest})
                    if wait:
                        locked.set()
                        await release.wait()
                    standing = await read_standing_budget(db, policy)
                    quote = policy.reservation("test")
                    if standing.remaining_usd is None or quote is None or quote > standing.remaining_usd:
                        return False
                    db.add(ProductInferenceRequest(
                        id=identity, request_key=identity, logical_key=identity, session_id="s", turn_id="t",
                        actor_id="a", authority_version="v", model="test", gateway_scope="g", key_hash="k",
                        status="dispatching", created_at=datetime.now(UTC).isoformat(), reserved_usd=str(quote),
                        budget_digest=policy.digest, owner_pid=1, owner_started=datetime.now(UTC).isoformat(),
                    ))
                    return True

            first = asyncio.create_task(attempt("one", True))
            await asyncio.wait_for(locked.wait(), 5)
            second = asyncio.create_task(attempt("two", False))
            release.set()
            self.assertEqual(await asyncio.wait_for(asyncio.gather(first, second), 10), [True, False])
        finally:
            await engine.dispose()

    async def test_concurrent_full_admission_commits_one_reservation(self):
        url = os.environ["HAR683_TEST_POSTGRES"]
        schema = "budget_" + uuid4().hex
        bootstrap = create_async_engine(url)
        async with bootstrap.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        await bootstrap.dispose()
        engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
        try:
            async with engine.begin() as conn:
                for table in (User.__table__, Session.__table__, Turn.__table__, AgentGraphAdmission.__table__,
                              ProductInferenceRequest.__table__, InferenceUsage.__table__):
                    await conn.run_sync(table.create)
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            async with sessions.begin() as db:
                db.add(User(id="actor", username="actor", display_name="actor", password="unused"))
                await db.flush()
                for index in range(2):
                    db.add(Session(id=f"session{index}", owner_id="actor", model="test", status="running",
                                   active_turn=f"turn{index}"))
                await db.flush()
                for index in range(2):
                    db.add(Turn(id=f"turn{index}", session_id=f"session{index}", actor_id="actor",
                                request_key=f"turn{index}", request_fingerprint="f", prompt="synthetic",
                                model="test", status="running", workflow_id=f"turn{index}"))
            route = InferenceRoute(alias="test", model="test-model", transport="litellm")
            settings = SimpleNamespace(product_mode="existing", inference_acceptance=None, inference_budget=budget(),
                                       model_routes=(route,), models=["test"])
            arrivals = 0
            ready = asyncio.Event()

            async def grants(*_args):
                nonlocal arrivals
                arrivals += 1
                if arrivals == 2:
                    ready.set()
                await asyncio.wait_for(ready.wait(), 5)
                return []

            database = SimpleNamespace(sessions=sessions, settings=settings, _check_product_turn=AsyncMock(),
                scope_grants=grants, acceptance=SimpleNamespace(authorize_reviewer=AsyncMock()))
            product_settings = SimpleNamespace(taskonaut_separate_broker=False, taskonaut_runtime_role="standalone",
                max_agent_iterations=0, max_concurrent_model_requests=2,
                litellm_api_base="https://example.invalid/v1", litellm_api_key="synthetic")
            service = ProductInferenceService(database, product_settings, None)
            service.started = True
            service.model_route = lambda _scope: route
            service.slots = SimpleNamespace(capacity=2, acquire=AsyncMock(return_value=object()),
                release_async=AsyncMock(), ownership=lambda: (1, datetime.now(UTC).isoformat()))

            async def attempt(index):
                scope = SimpleNamespace(turn_id=f"turn{index}", session_id=f"session{index}", actor_id="actor",
                    model="test", surface="review", graph=None, grants=[], acceptance_review_id="review",
                    product_grant=SimpleNamespace(authority_version="v1"))
                activity = InferenceActivity(database, scope, f"activity{index}", logical_identity=f"activity{index}")
                request = httpx.Request("POST", "https://example.invalid/v1/responses",
                    headers={"authorization": "Bearer synthetic"}, json={"model": "test-model",
                        "max_output_tokens": 100, "num_retries": 0, "disable_fallbacks": True},
                    extensions={"taskonaut_route": route})
                try:
                    admission = await service.admit(request, activity.capture(request))
                except InferenceAdmissionError as error:
                    return str(error)
                await admission.close()
                return "admitted"

            outcomes = await asyncio.wait_for(asyncio.gather(attempt(0), attempt(1)), 10)
            self.assertCountEqual(outcomes, ["admitted", "The standing inference budget is exhausted."])
            async with sessions.begin() as db:
                rows = (await db.execute(select(ProductInferenceRequest))).scalars().all()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0].status, "dispatching")
                rows[0].status = "failed"
                standing = await read_standing_budget(db, settings.inference_budget)
                self.assertEqual(standing.open_reservations_usd, Decimal("0.000612"))
                self.assertEqual(len((await db.execute(select(InferenceUsage))).scalars().all()), 1)
        finally:
            await engine.dispose()
