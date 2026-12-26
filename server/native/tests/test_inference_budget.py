"""Standing inference budget: wire ceiling, tariff reservation and durable cap."""

import asyncio
import hashlib
import json
import os
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx2 as httpx
from cryptography.fernet import Fernet
from opentelemetry import trace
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
    ObservedStream,
)
from taskonaut.models import Session, Turn, User
from taskonaut.product_inference import (
    INCLUDED_COST_SOURCE,
    Admission,
    InferenceAdmissionError,
    ProductInferenceRequest,
    ProductInferenceService,
    included_gateway_scope,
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

    def test_six_grants_accept_seventh_only_with_owner_approval(self):
        chain = [self.previous]
        for number in range(2, 8):
            previous = chain[-1]
            raised = previous.budget.model_copy(update={"max_cost_usd": Decimal(10 + number)})
            chain.append(grant(raised, predecessor=previous.budget, acceptance=f"acceptance/{number}"))
        six = {"operating_inference_grant": chain[5].model_dump(mode="json"),
               "operating_inference_grant_history": [grant_history_entry(item) for item in chain[:5]]}
        validate_operating_budget(chain[5].budget, six)
        with self.assertRaises(InstallationError):
            validate_operating_budget(chain[6].budget, six)
        seven = {"operating_inference_grant": chain[6].model_dump(mode="json"),
                 "operating_inference_grant_history": [grant_history_entry(item) for item in chain[:6]]}
        validate_operating_budget(chain[6].budget, seven)
        self.assertEqual(read_grant_history(seven["operating_inference_grant_history"]), chain[:6])

    def test_amendment_replaces_explicit_caps_with_protected_provider_bounds(self):
        tariff, = self.previous_budget.tariffs
        self.assertNotIn("native", self.previous.model_dump(mode="json")["budget"]["tariffs"][0])
        native = {"model": "provider-model", "input_tokens": 900000, "output_tokens": 128000}
        amended = operating_budget(max_input_tokens=None, output_limit=None,
                                   tariffs=[{**tariff.model_dump(), "native": native}])
        current = grant(amended, predecessor=self.previous_budget, acceptance="native")
        validate_grant_chain([self.previous, current])
        self.assertEqual(current.budget.since, self.previous_budget.since)
        self.assertEqual(current.budget.max_cost_usd, self.previous_budget.max_cost_usd)
        with self.assertRaises(ValueError):
            grant(operating_budget(max_input_tokens=None, output_limit=None))
        with self.assertRaises(ValueError):
            validate_amendment(current, grant(self.previous_budget, predecessor=amended, acceptance="remove"))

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
        raised = operating_budget(output_limit=16384, tariffs=OPERATING_TARIFFS)
        validate_amendment(self.previous, grant(
            raised, predecessor=self.previous_budget, acceptance="acceptance/output-16384"))
        self.assertEqual(raised.reservation("gpt-6.1-sol"), Decimal("2.260992"))

    def test_amendment_raises_cost_ceiling_only_with_a_new_owner_acceptance(self):
        raised = operating_budget(max_cost_usd=Decimal(50), tariffs=OPERATING_TARIFFS)
        validate_amendment(self.previous, grant(
            raised, predecessor=self.previous_budget, acceptance="acceptance/cap-50"))
        validate_amendment(self.previous, grant(
            operating_budget(max_cost_usd=Decimal("50.01"), tariffs=OPERATING_TARIFFS),
            predecessor=self.previous_budget, acceptance="acceptance/cap-over-50"))
        with self.assertRaises(ValueError):
            operating_budget(max_cost_usd=Decimal("Infinity"))
        with self.assertRaises(ValueError):
            validate_grant_chain([grant(raised.model_copy(update={"max_cost_usd": Decimal(51)}))])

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
        third_budget = self.amended_budget.model_copy(update={"max_cost_usd": Decimal(20)})
        third = grant(third_budget, predecessor=self.amended_budget, acceptance="acceptance/initial")
        with self.assertRaises(ValueError):
            validate_grant_chain([self.previous, self.amended, third])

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
    async def test_seventh_owner_amendment_uses_protected_existing_chain(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = operating_amendment_fixture(directory)
            chain = [fixture.current]
            for number in range(2, 7):
                previous = chain[-1]
                raised = previous.budget.model_copy(update={"max_cost_usd": Decimal(10 + number)})
                chain.append(previous.model_copy(update={
                    "acceptance_reference": f"acceptance/{number}", "budget": raised,
                    "budget_digest": raised.digest, "predecessor_budget": previous.budget,
                    "predecessor_digest": previous.budget_digest,
                }))
            state = {**fixture.state, "operating_inference_grant": chain[-1].model_dump(mode="json"),
                     "operating_inference_grant_history": [grant_history_entry(item) for item in chain[:-1]]}
            write_state(fixture.env, state)
            previous_env = {**fixture.env, "TASKONAUT_INFERENCE_BUDGET": chain[-1].budget.model_dump_json()}
            predecessor_path, predecessor_hash = private_json(directory, "six.json", previous_env)
            state_hash = hashlib.sha256((Path(directory) / "installation.json").read_bytes()).hexdigest()
            seventh_budget = chain[-1].budget.model_copy(update={
                "max_cost_usd": Decimal(17), "output_limit": 16384,
            })
            seventh = chain[-1].model_copy(update={
                "acceptance_reference": "acceptance/7", "budget": seventh_budget,
                "budget_digest": seventh_budget.digest, "predecessor_budget": chain[-1].budget,
                "predecessor_digest": chain[-1].budget_digest, "source_state_sha256": state_hash,
                "predecessor_configuration_sha256": predecessor_hash,
            })
            manifest, manifest_hash = private_json(directory, "seventh.json", seventh.model_dump(mode="json"))
            args = SimpleNamespace(manifest=manifest, manifest_sha256=manifest_hash,
                predecessor_configuration=predecessor_path, predecessor_sha256=predecessor_hash,
                state_sha256=state_hash, timeout=1)
            next_env = {**fixture.env, "TASKONAUT_INFERENCE_BUDGET": seventh_budget.model_dump_json()}
            with self.assertRaises(InstallationError):
                configuration(next_env, state)

            @asynccontextmanager
            async def fence(*args, **kwargs):
                yield

            pin = SimpleNamespace(generation=1, fingerprint="f" * 64)
            with patch("taskonaut.deployment_guard.recorded_upgrade_pause", return_value=pin), \
                 patch("taskonaut.deployment_guard.split_guard", fence), \
                 patch("taskonaut.deployment.deployment_bootstrap.installation_lock", fence), \
                 patch("taskonaut.deployment.deployment_checks.validate"):
                result = await amend_operating_grant(args, next_env)
            self.assertEqual(result["operating_grant"], "amended")
            approved = read_state(next_env)
            self.assertEqual(read_grant_history(approved["operating_inference_grant_history"]), chain)
            self.assertEqual(approved["operating_inference_grant"], seventh.model_dump(mode="json"))
            self.assertEqual(seventh_budget.since, chain[0].budget.since)
            self.assertEqual(seventh_budget.tariffs, chain[0].budget.tariffs)
            self.assertEqual(configuration(next_env, approved)["TASKONAUT_INFERENCE_BUDGET"],
                             seventh_budget.model_dump_json())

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
                    max_cost_usd=Decimal(55),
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
                self.assertEqual(second_budget.since, fixture.amended_budget.since)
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

    def test_no_default_cap_reserves_native_window_and_peak_price(self):
        tariff = budget().tariffs[0].model_dump()
        native = {"model": "test-model", "input_tokens": 900000, "output_tokens": 128000,
                  "peak_input_usd_per_million": "1", "peak_output_usd_per_million": "2"}
        policy = InferenceBudget(max_cost_usd=10, tariffs=[{**tariff, "native": native}])
        self.assertIsNone(policy.output_limit)
        self.assertIsNone(policy.max_input_tokens)
        self.assertEqual(policy.context_window("test"), 900000)
        self.assertEqual(policy.reservation("test"), Decimal("1.156"))
        wire = self.wire()
        del wire["max_output_tokens"]
        policy.validate_wire("test", wire)
        for change in ({"max_output_tokens": None}, {"max_output_tokens": 128001}, {"model": "other"},
                       {"max_tokens": 32}, {"num_retries": 1}, {"disable_fallbacks": False}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                policy.validate_wire("test", {**wire, **change})
        for bad in ({"peak_input_usd_per_million": "0.1"}, {"output_tokens": 0}, {"input_tokens": True}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                InferenceBudget(max_cost_usd=10, tariffs=[{**tariff, "native": {**native, **bad}}])
        limited = InferenceBudget(max_cost_usd=10, tariffs=policy.tariffs, max_input_tokens=4096, output_limit=100)
        self.assertEqual(limited.context_window("test"), 4096)
        self.assertEqual(limited.reservation("test"), Decimal("0.9002"))
        limited.validate_wire("test", self.wire())
        with self.assertRaises(ValueError):
            limited.validate_wire("test", wire)

    def test_missing_native_metadata_does_not_restore_an_implicit_output_limit(self):
        old = budget(output_limit=8192)
        missing = InferenceBudget.model_validate(old.model_dump(exclude={"output_limit"}))
        self.assertIsNone(missing.output_limit)
        self.assertIsNone(missing.reservation("test"))
        self.assertNotEqual(missing.digest, old.digest)
        with self.assertRaises(ValueError):
            missing.validate_wire("test", self.wire())
        with self.assertRaises(ValueError):
            old.validate_wire("test", self.wire(max_output_tokens=8193))
        raised = budget(output_limit=16384)
        raised.validate_wire("test", self.wire(max_output_tokens=16384))
        self.assertEqual(raised.reservation("test") - old.reservation("test"), Decimal("0.008192"))
        with self.assertRaises(ValueError):
            budget(output_limit=16385)

    def test_shared_provider_window_reserves_the_more_expensive_tokens_first(self):
        native = {"model": "test-model", "input_tokens": 100000, "output_tokens": 30000, "shared_context": True}
        for inputs, outputs, expected in ((1, 3, "0.16"), (3, 1, "0.3"), (2, 2, "0.2")):
            policy = InferenceBudget(max_cost_usd=1, tariffs=[{
                "alias": "test", "input_usd_per_million": inputs, "output_usd_per_million": outputs,
                "native": native,
            }])
            self.assertEqual(policy.reservation("test"), Decimal(expected))
        with self.assertRaises(ValueError):
            budget(tariffs=[{**budget().tariffs[0].model_dump(), "native": {**native, "output_tokens": 100001}}])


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
        wait = patch("taskonaut.product_inference.BUDGET_HOLD_WAIT_SECONDS", 0)
        wait.start()
        self.addCleanup(wait.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{directory.name}/ledger.sqlite")
        self.addAsyncCleanup(self.engine.dispose)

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
            tracer=trace.NoOpTracer(),
            sessions=self.sessions,
            settings=SimpleNamespace(inference_acceptance=None, inference_budget=self.policy, model_timeout_seconds=300),
            _check_product_turn=AsyncMock(), scope_grants=AsyncMock(return_value=[]),
            acceptance=SimpleNamespace(authorize_reviewer=AsyncMock()),
        )
        self.service = ProductInferenceService(
            self.database, SimpleNamespace(taskonaut_separate_broker=False, max_agent_iterations=0),
            SimpleNamespace(database=SimpleNamespace(check_owner=lambda: None)),
        )
        self.service.validate_request = lambda request, capture: ("gateway", "key")
        self.service.model_route = lambda scope: SimpleNamespace(
            alias="test", model="test", transport="litellm", protocol="responses", decision_bound=None,
            authorize=lambda role: None,
        )
        self.release_event = asyncio.Event()
        self.service.slots = SimpleNamespace(acquire=AsyncMock(return_value=object()),
            release_async=AsyncMock(side_effect=lambda _: self.release_event.set()),
            ownership=lambda: (1, datetime.now(UTC).isoformat()), check=lambda: None)
        self.service._check_owner()
        self.scope = SimpleNamespace(turn_id="turn", session_id="session", actor_id="actor", model="test",
            surface="review", graph=None, grants=[], acceptance_review_id="review",
            product_grant=SimpleNamespace(authority_version="v1"))
        async with self.sessions.begin() as db:
            db.add(Turn(id="turn", session_id="session", actor_id="actor", request_key="turn",
                        request_fingerprint="f", prompt="fixture", model="test", status="running",
                        workflow_id="turn"))

    async def admit(self, identity, model="test"):
        activity = InferenceActivity(self.database, self.scope, identity, logical_identity=identity)
        request = httpx.Request("POST", "https://example.invalid/responses", json={"model": model})
        capture = activity.capture(request)
        return await self.service.admit(request, capture)

    async def wait_for_releases(self, count):
        while self.service.slots.release_async.await_count < count:
            self.release_event.clear()
            if self.service.slots.release_async.await_count < count:
                await asyncio.wait_for(self.release_event.wait(), 5)

    def admission_task(self, coroutine):
        task = asyncio.create_task(coroutine)

        async def cleanup():
            if not task.done():
                task.cancel()
            result = (await asyncio.gather(task, return_exceptions=True))[0]
            if isinstance(result, tuple):
                result = result[0]
            if isinstance(result, Admission):
                await result.close()

        self.addAsyncCleanup(cleanup)
        return task

    async def test_conflicting_priced_stream_remains_unknown_in_broker_receipt(self):
        activity = InferenceActivity(self.database, self.scope, "conflict", logical_identity="conflict")
        request = httpx.Request("POST", "https://example.invalid/responses", json={"model": "test", "stream": True})
        capture = activity.capture(request)
        admission = await self.service.admit(request, capture)
        capture.headers(httpx.Response(200, headers={"content-type": "text/event-stream"}))
        body = (
            b'data: {"type":"response.failed","response":{"status":"failed"}}\n\n'
            b'data: {"type":"response.completed","response":{"status":"completed",'
            b'"usage":{"cost":"0.0001"}}}\n\n'
        )
        try:
            with self.assertRaisesRegex(RuntimeError, "without a completed response"):
                async for _ in ObservedStream(httpx.ByteStream(body), capture):
                    pass
        finally:
            await admission.close()
        async with self.sessions() as db:
            row = await db.get(ProductInferenceRequest, admission.id)
            usage = await db.get(InferenceUsage, capture.values["id"])
            self.assertEqual((row.status, usage.status), ("unknown", "interrupted"))
            self.assertEqual((row.cost_usd, usage.cost_usd, usage.cost_status),
                             ("0.0001", "0.0001", "actual"))
            self.assertEqual(usage.coverage_error, "inconsistent_response_terminal")

    async def fallback_dispatch(self, status, body, *, cap="0.01", declared_length=None,
                                alternate_refuses=False, enabled=True, fallback_effort=None):
        """Exercise the real broker and transport with graph authority stubbed."""
        from taskonaut.agent_graph_contracts import AgentNode

        routes = (
            InferenceRoute(alias="test", model="primary-model", transport="litellm"),
            InferenceRoute(alias="alternate", model="alternate-model", transport="litellm",
                           supported_efforts=("xhigh",)),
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
        self.database.authorize_scope = AsyncMock()
        node = AgentNode(id="agent", label="Agent", outcomes=("done",), selection={"model": "test"},
                         fallback_model="alternate" if enabled else None, fallback_effort=fallback_effort)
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
            with INFERENCE_ACTIVITY.set(activity):
                response = await transport.handle_async_request(httpx.Request(
                    "POST", "https://example.invalid/responses",
                    json={"model": "primary-model", "max_output_tokens": 100,
                          "num_retries": 0, "disable_fallbacks": True},
                    headers={"authorization": "Bearer fixture"},
                ))
                await response.aread()
                await response.aclose()
                return response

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

    async def test_broker_fallback_serializes_its_own_effort(self):
        body = b'{"error":{"type":"payment_required","code":"402"}}'
        sent, dispatch = await self.fallback_dispatch(402, body, fallback_effort="xhigh")
        self.service.validate_request = ProductInferenceService.validate_request.__get__(self.service)
        self.service.started = True
        self.service.settings.litellm_api_base = "https://example.invalid"
        self.service.settings.litellm_api_key = "fixture"
        self.service.settings.max_concurrent_model_requests = 1
        self.service.slots.capacity = 1
        self.database.settings.models = ["test", "alternate"]
        self.assertEqual((await dispatch()).status_code, 200)
        self.assertNotIn("reasoning", sent[0])
        self.assertEqual(sent[1]["reasoning"], {"effort": "xhigh"})
        calls = self.database.graphs.admit_inference.await_args_list
        self.assertEqual(calls[-1].args[2]["reasoning"], {"effort": "xhigh"})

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
        self.assertEqual(caught.exception.basis, "budget_holds")
        async with self.sessions.begin() as db:
            row = await db.scalar(select(ProductInferenceRequest))
            row.status = "unknown"
        with self.assertRaises(InferenceAdmissionError) as caught:
            await self.admit("basis-2")
        self.assertEqual(caught.exception.basis, "standing_budget")

    async def test_overcommitted_budget_is_not_mistaken_for_temporary_hold(self):
        first = await self.admit("overcommitted-first")
        await first.close()
        async with self.sessions.begin() as db:
            row = await db.scalar(select(ProductInferenceRequest))
            row.reserved_usd = "0.01"
            db.add(ProductInferenceRequest(
                id="settled", request_key="settled", logical_key="settled", session_id="session",
                turn_id="turn", actor_id="actor", authority_version="v1", model="test",
                gateway_scope="gateway", key_hash="key", status="completed",
                created_at=datetime.now(UTC).isoformat(), cost_usd="0.001", cost_source="gateway",
                owner_pid=1, owner_started=datetime.now(UTC).isoformat(),
            ))
        with self.assertRaises(InferenceAdmissionError) as caught:
            await self.admit("overcommitted-second")
        self.assertEqual(caught.exception.basis, "standing_budget")

    def test_budget_hold_timeout_has_a_distinct_public_notice(self):
        from temporalio.exceptions import ApplicationError

        from taskonaut.product_continuation_errors import (
            INFERENCE_BUDGET_HOLDS_MESSAGE,
            admission_error_type,
            public_inference_message,
        )

        error = ApplicationError("sanitized", type=admission_error_type("budget_holds"), non_retryable=True)
        self.assertEqual(public_inference_message(error), INFERENCE_BUDGET_HOLDS_MESSAGE)

    async def test_wait_rechecks_after_settlement_without_duplicate_reservation(self):
        first = await self.admit("wait-first")
        await first.close()
        with patch("taskonaut.product_inference.BUDGET_HOLD_WAIT_SECONDS", 2), \
             patch("taskonaut.product_inference.BUDGET_HOLD_POLL_SECONDS", 0.01):
            waiting = asyncio.create_task(self.admit("wait-second"))
            for _ in range(100):
                if self.service.slots.release_async.await_count >= 2:
                    break
                await asyncio.sleep(0.01)
            self.assertFalse(waiting.done())
            async with self.sessions.begin() as db:
                row = await db.scalar(select(ProductInferenceRequest))
                row.status, row.cost_usd, row.cost_source = "completed", "0.0001", "gateway"
            admitted = await asyncio.wait_for(waiting, 1)
            await admitted.close()
        async with self.sessions() as db:
            rows = (await db.execute(select(ProductInferenceRequest))).scalars().all()
            self.assertEqual(len(rows), 2)
            self.assertEqual(len({row.logical_key for row in rows}), 2)

    async def _active_included(self, identity="included"):
        key_hash = "a" * 64
        self.service.validate_request = lambda request, capture: (
            (included_gateway_scope(key_hash), key_hash)
            if capture.activity.scope.model == "included" else ("gateway", "key")
        )
        self.service.model_route = lambda scope: SimpleNamespace(
            alias=scope.model, model=scope.model, transport="litellm", protocol="responses",
            decision_bound=None, included_only=scope.model == "included", authorize=lambda role: None,
        )
        scope = SimpleNamespace(**{**vars(self.scope), "model": "included"})
        activity = InferenceActivity(self.database, scope, identity, logical_identity=identity)
        request = httpx.Request("POST", "https://example.invalid/responses", json={"model": "included"})
        capture = activity.capture(request)
        admission = await self.service.admit(request, capture)
        return admission, capture

    async def test_active_included_waits_for_real_settlement_before_metered_admission(self):
        included, capture = await self._active_included()
        try:
            async with self.sessions() as db:
                standing = await read_standing_budget(db, self.policy)
                self.assertEqual((standing.coverage, standing.unknown_dispatched_count), ("incomplete", 1))
            with patch("taskonaut.product_inference.BUDGET_HOLD_WAIT_SECONDS", 2):
                waiting = self.admission_task(self.admit("metered"))
                await self.wait_for_releases(1)
                self.assertFalse(waiting.done())
                self.assertEqual(self.service.slots.release_async.await_count, 1)
                capture.values.update(status="completed", finished_at=datetime.now(UTC).isoformat(),
                                      cost_source=INCLUDED_COST_SOURCE)
                capture.finished, capture.terminal = True, True
                await self.service.observe(capture)
                async with self.sessions() as db:
                    row = await db.get(ProductInferenceRequest, included.id)
                    usage = await db.get(InferenceUsage, capture.values["id"])
                    self.assertEqual(
                        (row.status, row.cost_source, usage.status, usage.cost_status, usage.cost_source),
                        ("completed", INCLUDED_COST_SOURCE, "completed", "missing", INCLUDED_COST_SOURCE),
                    )
                done = self.service.active_included[included.id]
                await included.close()
                self.assertTrue(done.is_set())
                self.assertNotIn(included.id, self.service.active_included)
                paid = await asyncio.wait_for(waiting, 1)
                await paid.close()
            async with self.sessions() as db:
                standing = await read_standing_budget(db, self.policy)
                rows = (await db.scalars(select(ProductInferenceRequest))).all()
                self.assertEqual(len(rows), 2)
                self.assertEqual((standing.coverage, standing.excluded_subscription_requests), ("complete", 1))
                self.assertEqual(sum(row.reserved_usd is not None for row in rows), 1)
        finally:
            await included.close()
        self.assertEqual(self.service.slots.acquire.await_count, self.service.slots.release_async.await_count)

    async def test_active_included_closes_while_ledger_snapshot_is_in_flight(self):
        await self._close_during_snapshot(await self._active_included())

    async def test_active_included_starts_and_closes_during_ledger_read(self):
        await self._close_during_snapshot(None)

    async def _close_during_snapshot(self, initial):
        async def read_snapshot(db, budget):
            if read.await_count != 1:
                return await read_standing_budget(db, budget)
            included, capture = initial or await self._active_included()
            try:
                pending = await read_standing_budget(db, budget)
                self.assertEqual(pending.unknown_dispatched_count, 1)
                capture.values.update(status="completed", finished_at=datetime.now(UTC).isoformat(),
                                      cost_source=INCLUDED_COST_SOURCE)
                capture.finished, capture.terminal = True, True
                await self.service.observe(capture)
                return pending
            finally:
                await included.close()

        with (
            patch("taskonaut.product_inference.BUDGET_HOLD_WAIT_SECONDS", 2),
            patch("taskonaut.product_inference.read_standing_budget", side_effect=read_snapshot) as read,
        ):
            paid = await self.admit("concurrent-close")
            await paid.close()
            self.assertEqual(read.await_count, 2)
            self.assertFalse(self.service.closing_during_read)

    async def assert_unwaitable_coverage(self, admission):
        attempts = self.service.slots.acquire.await_count
        with (
            patch("taskonaut.product_inference.BUDGET_HOLD_WAIT_SECONDS", 30),
            self.assertRaises(InferenceAdmissionError) as caught,
        ):
            await asyncio.wait_for(admission, 5)
        self.assertEqual(caught.exception.basis, "incomplete_coverage")
        self.assertEqual(self.service.slots.acquire.await_count, attempts + 1)

    async def test_active_included_timeout_and_unknown_are_fail_closed(self):
        included, _ = await self._active_included()
        try:
            with patch.object(self.database.settings, "model_timeout_seconds", 0.05):
                with self.assertRaises(InferenceAdmissionError) as caught:
                    await self.admit("timeout")
                self.assertEqual(caught.exception.basis, "budget_holds")
            async with self.sessions.begin() as db:
                row = await db.get(ProductInferenceRequest, included.id)
                row.status = "unknown"
            await self.assert_unwaitable_coverage(self.admit("unknown"))
            async with self.sessions() as db:
                self.assertEqual(len((await db.scalars(select(ProductInferenceRequest))).all()), 1)
        finally:
            await included.close()
        self.assertEqual(self.service.slots.acquire.await_count, self.service.slots.release_async.await_count)

    async def test_active_included_paid_waiter_precedes_later_included(self):
        from native.tests.test_trace_correlation import recording_tracer

        included, capture = await self._active_included()
        tracer, exporter = recording_tracer()
        paid_committed = asyncio.Event()
        admit_once = self.service._admit_once

        async def observe_admission(request, capture, token, deadline):
            admitted = await admit_once(request, capture, token, deadline)
            if capture.activity.logical_identity == "paid-fair":
                paid_committed.set()
            elif capture.activity.logical_identity == "included-later":
                self.assertTrue(paid_committed.is_set())
            return admitted

        try:
            with patch("taskonaut.product_inference.BUDGET_HOLD_WAIT_SECONDS", 0.01), \
                 patch.object(self.database, "tracer", tracer), \
                 patch.object(self.service, "_admit_once", side_effect=observe_admission):
                waiting = self.admission_task(self.admit("paid-fair"))
                await self.wait_for_releases(1)
                self.assertEqual(len(self.service.included_waiters), 1)
                later = self.admission_task(self._active_included("included-later"))
                await self.wait_for_releases(2)
                self.assertFalse(waiting.done())
                self.assertFalse(later.done())
                with self.assertRaises(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(waiting), 0.03)
                self.assertFalse(waiting.done())
                async with self.sessions() as db:
                    self.assertEqual(len((await db.scalars(select(ProductInferenceRequest))).all()), 1)
                capture.values.update(status="completed", finished_at=datetime.now(UTC).isoformat(),
                                      cost_source=INCLUDED_COST_SOURCE)
                capture.finished, capture.terminal = True, True
                await self.service.observe(capture)
                await included.close()
                paid = await asyncio.wait_for(waiting, 1)
                self.assertTrue(paid_committed.is_set())
                new_included, _ = await asyncio.wait_for(later, 1)
                await new_included.close()
                paid_span, included_span = exporter.get_finished_spans()
                for span in (paid_span, included_span):
                    self.assertEqual(span.name, "taskonaut.inference.admission")
                    self.assertGreater(span.attributes["taskonaut.inference.slot_us"], 0)
                    self.assertEqual(span.attributes["taskonaut.inference.hold_us"], 0)
                self.assertGreater(paid_span.attributes["taskonaut.inference.included_wait_us"], 0)
                self.assertEqual(paid_span.attributes["taskonaut.inference.gate_us"], 0)
                self.assertGreater(included_span.attributes["taskonaut.inference.gate_us"], 0)
                self.assertEqual(included_span.attributes["taskonaut.inference.included_wait_us"], 0)
                async with self.sessions() as db:
                    rows = (await db.scalars(select(ProductInferenceRequest))).all()
                    self.assertEqual(len(rows), 3)
                await paid.close()
        finally:
            await included.close()
        self.assertFalse(self.service.included_waiters)

    async def test_active_included_cancelled_paid_waiter_releases_gate(self):
        included, _ = await self._active_included()
        try:
            waiting = self.admission_task(self.admit("paid-cancel"))
            await self.wait_for_releases(1)
            self.assertEqual(len(self.service.included_waiters), 1)
            later = self.admission_task(self._active_included("included-after-cancel"))
            await self.wait_for_releases(2)
            self.assertFalse(later.done())
            waiting.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiting
            resumed, _ = await asyncio.wait_for(later, 1)
            await resumed.close()
            self.assertFalse(self.service.included_waiters)
        finally:
            await included.close()
        self.assertEqual(self.service.slots.acquire.await_count, self.service.slots.release_async.await_count)

    async def test_active_included_two_paid_waiters_one_cancelled(self):
        included, capture = await self._active_included()
        try:
            first = self.admission_task(self.admit("paid-first"))
            await self.wait_for_releases(1)
            second = self.admission_task(self.admit("paid-second"))
            await self.wait_for_releases(2)
            self.assertEqual(len(self.service.included_waiters), 2)
            later = self.admission_task(self._active_included("included-after-two"))
            await self.wait_for_releases(3)
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            self.assertEqual(len(self.service.included_waiters), 1)
            self.assertFalse(later.done())
            capture.values.update(status="completed", finished_at=datetime.now(UTC).isoformat(),
                                  cost_source=INCLUDED_COST_SOURCE)
            capture.finished, capture.terminal = True, True
            await self.service.observe(capture)
            await included.close()
            paid = await asyncio.wait_for(second, 1)
            resumed, _ = await asyncio.wait_for(later, 1)
            await paid.close()
            await resumed.close()
            self.assertFalse(self.service.included_waiters)
        finally:
            await included.close()

    async def test_active_included_wait_respects_shorter_graph_deadline(self):
        included, _ = await self._active_included()
        try:
            self.scope.graph = SimpleNamespace(
                run_id="turn", visit=1, graph=SimpleNamespace(revision=1), manifest_digest="manifest",
                node_id="agent", policy_digest="policy", selection=None,
            )
            self.scope.authority_id = None
            self.database.graphs = SimpleNamespace(
                admit_inference=AsyncMock(), authorize=AsyncMock(),
                remaining_seconds=AsyncMock(return_value=0.05),
            )
            entered_wait = asyncio.Event()
            admit_once = self.service._admit_once

            async def observe_wait(*args):
                try:
                    return await admit_once(*args)
                except InferenceAdmissionError as error:
                    if error.basis == "budget_holds":
                        entered_wait.set()
                    raise

            with patch.object(self.service, "_admit_once", side_effect=observe_wait):
                waiting = self.admission_task(self.admit("graph-timeout"))
                await asyncio.wait_for(entered_wait.wait(), 10)
                with self.assertRaises(InferenceAdmissionError) as caught:
                    await asyncio.wait_for(waiting, 1)
            self.assertEqual(caught.exception.basis, "budget_holds")
            self.assertFalse(self.service.included_waiters)
            async with self.sessions() as db:
                self.assertEqual(len((await db.scalars(select(ProductInferenceRequest))).all()), 1)
        finally:
            await included.close()
        self.assertEqual(self.service.slots.acquire.await_count, self.service.slots.release_async.await_count)

    async def test_active_included_graph_deadline_expires_after_wakeup(self):
        included, capture = await self._active_included()
        self.scope.graph = SimpleNamespace(
            run_id="turn", visit=1, graph=SimpleNamespace(revision=1), manifest_digest="manifest",
            node_id="agent", policy_digest="policy", selection=None,
        )
        self.scope.authority_id = None
        retry_started, resume = asyncio.Event(), asyncio.Event()
        calls = 0

        async def remaining_seconds(*_args):
            nonlocal calls
            calls += 1
            if calls == 2:
                retry_started.set()
                await resume.wait()
            return 30

        self.database.graphs = SimpleNamespace(
            admit_inference=AsyncMock(), authorize=AsyncMock(),
            remaining_seconds=AsyncMock(side_effect=remaining_seconds),
        )

        try:
            waiting = self.admission_task(self.admit("graph-expired-after-event"))
            await self.wait_for_releases(1)
            capture.values.update(status="completed", finished_at=datetime.now(UTC).isoformat(),
                                  cost_source=INCLUDED_COST_SOURCE)
            capture.finished, capture.terminal = True, True
            await self.service.observe(capture)
            await included.close()
            await asyncio.wait_for(retry_started.wait(), 5)
            # Cross the original graph deadline while the fresh authorization is in flight.
            loop = asyncio.get_running_loop()
            clock = loop.time
            with (
                patch.object(loop, "time", side_effect=lambda: clock() + 31),
                self.assertRaisesRegex(InferenceAdmissionError, "admission deadline expired"),
            ):
                resume.set()
                await asyncio.wait_for(waiting, 5)
            self.assertFalse(self.service.included_waiters)
            async with self.sessions() as db:
                self.assertEqual(len((await db.scalars(select(ProductInferenceRequest))).all()), 1)
        finally:
            resume.set()
            await included.close()

    async def test_first_slot_wait_expires_without_reserving_or_dispatching(self):
        self.database.settings.model_timeout_seconds = 0.05
        blocked = asyncio.Event()
        with patch.object(self.service.slots, "acquire", new=AsyncMock(side_effect=blocked.wait)) as slot:
            with self.assertRaisesRegex(InferenceAdmissionError, "admission deadline expired"):
                await asyncio.wait_for(self.admit("first-slot"), 1)
            slot.assert_awaited_once()
        self.service.slots.release_async.assert_not_awaited()
        self.assertFalse(self.service.active)
        async with self.sessions() as db:
            self.assertIsNone(await db.scalar(select(ProductInferenceRequest)))
            self.assertIsNone(await db.scalar(select(InferenceUsage)))

    async def test_active_included_slot_reacquisition_deadline_and_cancellation(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                included, capture = await self._active_included(f"included-slot-{cancel}")
                entered = asyncio.Event()
                try:
                    # The admission window covers preparing the fixture at real clock speed;
                    # the deadline remains a real asyncio timer throughout the scenario.
                    self.database.settings.model_timeout_seconds = 30
                    loop = asyncio.get_running_loop()
                    clock = loop.time
                    releases = self.service.slots.release_async.await_count
                    waiting = self.admission_task(self.admit(f"paid-slot-{cancel}"))
                    await self.wait_for_releases(releases + 1)
                    capture.values.update(status="completed", finished_at=datetime.now(UTC).isoformat(),
                                          cost_source=INCLUDED_COST_SOURCE)
                    capture.finished, capture.terminal = True, True
                    await self.service.observe(capture)

                    async def blocked_slot(entered=entered):
                        entered.set()
                        await asyncio.Event().wait()

                    with patch.object(self.service.slots, "acquire",
                                      new=AsyncMock(side_effect=blocked_slot)) as slot:
                        await included.close()
                        # Real timers stay armed while the retry blocks on its second slot wait.
                        await asyncio.wait_for(entered.wait(), 1)
                        if cancel:
                            waiting.cancel()
                            with self.assertRaises(asyncio.CancelledError):
                                await asyncio.wait_for(waiting, 1)
                        else:
                            # Cross the original 30 s deadline once so the real
                            # asyncio.timeout_at around the blocked slot wait expires on its own.
                            with (
                                patch.object(loop, "time", side_effect=lambda current=clock: current() + 31),
                                self.assertRaisesRegex(InferenceAdmissionError, "admission deadline expired"),
                            ):
                                await asyncio.wait_for(waiting, 1)
                        self.assertEqual(slot.await_count, 1)
                    self.assertFalse(self.service.included_waiters)
                    self.assertTrue(self.service.included_gate.is_set())
                    self.assertEqual(self.service.slots.acquire.await_count, self.service.slots.release_async.await_count)
                    async with self.sessions() as db:
                        paid = await db.scalar(select(ProductInferenceRequest).where(
                            ProductInferenceRequest.model == "test",
                        ))
                        self.assertIsNone(paid)
                        self.assertIsNone(await db.scalar(select(InferenceUsage).where(
                            InferenceUsage.model == "test",
                        )))
                finally:
                    await included.close()

    async def test_active_included_commit_after_deadline_is_known_unsent(self):
        included, capture = await self._active_included()
        committed, resume = asyncio.Event(), asyncio.Event()
        try:
            self.database.settings.model_timeout_seconds = 30
            waiting = self.admission_task(self.admit("paid-slow-commit"))
            await self.wait_for_releases(1)
            capture.values.update(status="completed", finished_at=datetime.now(UTC).isoformat(),
                                  cost_source=INCLUDED_COST_SOURCE)
            capture.finished, capture.terminal = True, True
            await self.service.observe(capture)
            begin = self.sessions.begin
            delayed = False

            def slow_begin():
                nonlocal delayed
                context = begin()
                if delayed:
                    return context
                delayed = True

                class SlowCommit:
                    async def __aenter__(self):
                        return await context.__aenter__()

                    async def __aexit__(self, *args):
                        result = await context.__aexit__(*args)
                        committed.set()
                        await resume.wait()
                        return result

                return SlowCommit()

            with patch.object(self.sessions, "begin", side_effect=slow_begin):
                await included.close()
                await asyncio.wait_for(committed.wait(), 5)
                async with self.sessions() as db:
                    row = await db.scalar(select(ProductInferenceRequest).where(
                        ProductInferenceRequest.model == "test",
                    ))
                    self.assertEqual(row.status, "dispatching")
                loop = asyncio.get_running_loop()
                clock = loop.time
                with (
                    patch.object(loop, "time", side_effect=lambda: clock() + 31),
                    self.assertRaises(InferenceAdmissionError) as refused,
                ):
                    resume.set()
                    await asyncio.wait_for(waiting, 5)
                self.assertEqual(refused.exception.basis, "admission_timeout")
            self.assertFalse(self.service.included_waiters)
            self.assertTrue(self.service.included_gate.is_set())
            async with self.sessions() as db:
                row = await db.scalar(select(ProductInferenceRequest).where(ProductInferenceRequest.model == "test"))
                usage = await db.get(InferenceUsage, row.request_key)
                self.assertEqual((row.status, usage.status, usage.coverage_error),
                                 ("not_dispatched", "not_dispatched", "not_dispatched"))
            self.assertEqual(self.service.slots.acquire.await_count, self.service.slots.release_async.await_count)
        finally:
            resume.set()
            await included.close()

    async def test_active_included_monitor_keeps_absolute_graph_deadline(self):
        self.scope.graph = SimpleNamespace(
            run_id="turn", visit=1, graph=SimpleNamespace(revision=1), manifest_digest="manifest",
            node_id="agent", policy_digest="policy", selection=None,
        )
        self.scope.authority_id = None
        calculated = []

        async def remaining_seconds(*_args):
            calculated.append(asyncio.get_running_loop().time())
            return 5

        self.database.graphs = SimpleNamespace(
            admit_inference=AsyncMock(), authorize=AsyncMock(),
            remaining_seconds=AsyncMock(side_effect=remaining_seconds),
        )
        with patch.object(self.service, "_monitor", new=AsyncMock()) as monitor:
            admission = await self.admit("graph-monitor")
            try:
                deadline = monitor.call_args.args[1]
                self.assertGreaterEqual(deadline, calculated[0] + 5)
                self.assertLess(deadline, calculated[0] + 5.1)
            finally:
                await admission.close()

    async def test_active_included_wait_revalidates_authority(self):
        included, capture = await self._active_included()
        try:
            waiting = self.admission_task(self.admit("authority-changed"))
            await self.wait_for_releases(1)
            self.assertEqual(len(self.service.included_waiters), 1)
            capture.values.update(status="completed", finished_at=datetime.now(UTC).isoformat(),
                                  cost_source=INCLUDED_COST_SOURCE)
            capture.finished, capture.terminal = True, True
            await self.service.observe(capture)
            self.database._check_product_turn.side_effect = PermissionError("authority changed")
            await included.close()
            with self.assertRaises(PermissionError):
                await asyncio.wait_for(waiting, 1)
            self.assertFalse(self.service.included_waiters)
            async with self.sessions() as db:
                self.assertEqual(len((await db.scalars(select(ProductInferenceRequest))).all()), 1)
        finally:
            await included.close()

    async def test_active_included_does_not_hide_another_unresolved_receipt(self):
        included, _ = await self._active_included()
        try:
            async with self.sessions.begin() as db:
                db.add(ProductInferenceRequest(
                    id="unknown", request_key="unknown", logical_key="unknown", session_id="session",
                    turn_id="turn", actor_id="actor", authority_version="v1", model="test",
                    gateway_scope="gateway", key_hash="key", status="unknown",
                    created_at=datetime.now(UTC).isoformat(), owner_pid=1,
                    owner_started=datetime.now(UTC).isoformat(),
                ))
            await self.assert_unwaitable_coverage(self.admit("mixed"))
        finally:
            await included.close()
        self.assertEqual(self.service.slots.acquire.await_count, self.service.slots.release_async.await_count)

    async def test_active_included_rejects_lost_owner_and_contradictory_receipt(self):
        included, capture = await self._active_included()
        try:
            async with self.sessions.begin() as db:
                usage = await db.get(InferenceUsage, capture.values["id"])
                usage.coverage_error = "invalid_usage"
            await self.assert_unwaitable_coverage(self.admit("contradiction"))
            async with self.sessions.begin() as db:
                usage = await db.get(InferenceUsage, capture.values["id"])
                usage.coverage_error = None
            done = self.service.active_included[included.id]
            await included.close()
            self.assertTrue(done.is_set())
            await self.assert_unwaitable_coverage(self.admit("lost-owner"))
        finally:
            await included.close()
        self.assertEqual(self.service.slots.acquire.await_count, self.service.slots.release_async.await_count)

    async def test_active_included_on_another_broker_is_not_waitable(self):
        included, _ = await self._active_included()
        try:
            foreign = ProductInferenceService(self.database, self.service.settings, self.service.store)
            foreign.slots = self.service.slots
            foreign.validate_request = self.service.validate_request
            foreign.model_route = self.service.model_route
            activity = InferenceActivity(self.database, self.scope, "foreign", logical_identity="foreign")
            request = httpx.Request("POST", "https://example.invalid/responses", json={"model": "test"})
            await self.assert_unwaitable_coverage(foreign.admit(request, activity.capture(request)))
            self.assertIn(included.id, self.service.active_included)
        finally:
            await included.close()
        self.assertEqual(self.service.slots.acquire.await_count, self.service.slots.release_async.await_count)

    async def test_active_included_wait_stops_on_unknown_or_cancellation(self):
        included, _ = await self._active_included()
        try:
            with patch("taskonaut.product_inference.BUDGET_HOLD_WAIT_SECONDS", 2):
                waiting = self.admission_task(self.admit("cancel-included-wait"))
                await self.wait_for_releases(1)
                self.assertFalse(waiting.done())
                waiting.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await waiting
                releases = self.service.slots.release_async.await_count
                waiting = self.admission_task(self.admit("becomes-unknown"))
                await self.wait_for_releases(releases + 1)
                async with self.sessions.begin() as db:
                    row = await db.get(ProductInferenceRequest, included.id)
                    row.status = "unknown"
                await included.close()
                with self.assertRaises(InferenceAdmissionError) as caught:
                    await asyncio.wait_for(waiting, 1)
                self.assertEqual(caught.exception.basis, "incomplete_coverage")
            async with self.sessions() as db:
                self.assertEqual(len((await db.scalars(select(ProductInferenceRequest))).all()), 1)
        finally:
            await included.close()
        self.assertEqual(self.service.slots.acquire.await_count, self.service.slots.release_async.await_count)

    async def test_active_included_commit_failure_signals_and_removes_registry(self):
        published = []

        def fail_commit(_session):
            published.extend(self.service.active_included.values())
            raise RuntimeError("commit failed")

        event.listen(AdmissionSession.sync_session_class, "before_commit", fail_commit, once=True)
        with self.assertRaisesRegex(RuntimeError, "commit failed"):
            await self._active_included()
        self.assertEqual(len(published), 1)
        self.assertTrue(published[0].is_set())
        self.assertEqual(self.service.active_included, {})
        self.assertEqual(self.service.slots.acquire.await_count, self.service.slots.release_async.await_count)

    async def test_active_included_close_signals_before_cancellable_cleanup(self):
        included, _ = await self._active_included()
        done = self.service.active_included[included.id]
        entered = asyncio.Event()

        async def release(_permit):
            entered.set()
            await asyncio.Event().wait()

        with patch.object(self.service.slots, "release_async", new=AsyncMock(side_effect=release)):
            close = self.admission_task(included.close())
            await asyncio.wait_for(entered.wait(), 1)
            self.assertTrue(done.is_set())
            self.assertNotIn(included.id, self.service.active_included)
            close.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await close

    async def test_wait_cancellation_and_unknown_hold_never_dispatch(self):
        first = await self.admit("cancel-first")
        await first.close()
        with patch("taskonaut.product_inference.BUDGET_HOLD_WAIT_SECONDS", 2), \
             patch("taskonaut.product_inference.BUDGET_HOLD_POLL_SECONDS", 0.01):
            waiting = asyncio.create_task(self.admit("cancel-second"))
            for _ in range(100):
                if self.service.slots.release_async.await_count >= 2:
                    break
                await asyncio.sleep(0.01)
            waiting.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiting
            async with self.sessions.begin() as db:
                row = await db.scalar(select(ProductInferenceRequest))
                row.status = "unknown"
            with self.assertRaises(InferenceAdmissionError) as caught:
                await self.admit("unknown-second")
            self.assertEqual(caught.exception.basis, "standing_budget")
        async with self.sessions() as db:
            self.assertEqual(len((await db.execute(select(ProductInferenceRequest))).scalars().all()), 1)

    async def test_wait_rechecks_the_captured_budget_policy(self):
        first = await self.admit("policy-first")
        await first.close()

        def validate(_request, capture):
            if capture.budget_digest != self.database.settings.inference_budget.digest:
                raise InferenceAdmissionError("The standing inference budget changed before admission.")
            return "gateway", "key"

        self.service.validate_request = validate
        with patch("taskonaut.product_inference.BUDGET_HOLD_WAIT_SECONDS", 2), \
             patch("taskonaut.product_inference.BUDGET_HOLD_POLL_SECONDS", 0.01):
            waiting = asyncio.create_task(self.admit("policy-second"))
            for _ in range(100):
                if self.service.slots.release_async.await_count >= 2:
                    break
                await asyncio.sleep(0.01)
            self.database.settings.inference_budget = budget(max_cost_usd=Decimal("0.02"))
            with self.assertRaisesRegex(InferenceAdmissionError, "changed before admission"):
                await asyncio.wait_for(waiting, 1)
        async with self.sessions() as db:
            self.assertEqual(len((await db.execute(select(ProductInferenceRequest))).scalars().all()), 1)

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
        with INFERENCE_ACTIVITY.set(activity):
            response = await InferenceUsageTransport(
                DeniedBroker(), require_admission=True,
            ).handle_async_request(httpx.Request(
                "POST", "https://example.invalid/responses", json={"model": "test"},
            ))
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
            ("catalog_unavailable", "catalog_unavailable"),
            ("admission_timeout", "admission_timeout"),
            ("access_denied", "access_denied"),
            ("graph_model_steps", "graph_model_steps"),
            ("graph_inference_requests", "graph_inference_requests"),
            ("node_inference_requests", "node_inference_requests"),
            ("authority_inference_requests", "authority_inference_requests"),
            ("prior_dispatch", "prior_dispatch"),
            ("provider_quota", "other"),
        ):
            with self.subTest(header=header):
                activity = InferenceActivity(self.database, self.scope, "split", logical_identity="split")
                with INFERENCE_ACTIVITY.set(activity):
                    response = await InferenceUsageTransport(
                        DeniedBroker(header), require_admission=True,
                    ).handle_async_request(httpx.Request(
                        "POST", "https://example.invalid/responses", json={"model": "test"},
                    ))
                self.assertEqual(response.status_code, 409)
                self.assertEqual(activity.admission_error.basis, expected)

    async def test_graph_allowance_refusal_keeps_its_finite_basis(self):
        from taskonaut.agent_graph_service import GraphBudgetExceeded

        self.database.graphs = SimpleNamespace(
            admit_inference=AsyncMock(side_effect=[
                GraphBudgetExceeded(
                    "The finite graph dispatch allowance is exhausted.", resource="model_steps",
                ),
                GraphBudgetExceeded("graph", resource="graph_inference_requests"),
                GraphBudgetExceeded("node", resource="node_inference_requests"),
                GraphBudgetExceeded("authority", resource="authority_inference_requests"),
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
        for identity, basis in (
            ("graph-refused", "graph_model_steps"),
            ("graph-requests", "graph_inference_requests"),
            ("node-requests", "node_inference_requests"),
            ("authority-requests", "authority_inference_requests"),
            ("graph-other", "other"),
        ):
            with self.subTest(basis=basis), self.assertRaises(InferenceAdmissionError) as caught:
                await self.admit(identity)
            self.assertEqual(caught.exception.basis, basis)
        self.assertEqual(self.database.graphs.exhaust.await_count, 5)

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
        with self.assertRaisesRegex(InferenceAdmissionError, "temporarily held"):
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
        from temporalio.exceptions import ActivityError, ApplicationError

        from taskonaut.product_continuation_errors import (
            INFERENCE_INCOMPLETE_COVERAGE_MESSAGE,
            INFERENCE_INCOMPLETE_COVERAGE_TYPE,
            admission_error_type,
            public_inference_message,
        )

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
        with INFERENCE_ACTIVITY.set(activity):
            with self.assertRaisesRegex(InferenceAdmissionError, "incomplete coverage") as caught:
                await transport.handle_async_request(httpx.Request(
                    "POST", "https://example.invalid/responses", json={"model": "test"},
                ))
        self.assertEqual(caught.exception.basis, "incomplete_coverage")
        self.assertEqual(underlying.calls, 0)
        application = ApplicationError(
            "sanitized", type=admission_error_type(caught.exception.basis), non_retryable=True,
        )
        self.assertEqual(application.type, INFERENCE_INCOMPLETE_COVERAGE_TYPE)
        wrapper = ActivityError(
            "activity failed", scheduled_event_id=1, started_event_id=2,
            identity="worker", activity_type="model", activity_id="1", retry_state=None,
        )
        wrapper.__cause__ = application
        notice = public_inference_message(wrapper)
        self.assertEqual(notice, INFERENCE_INCOMPLETE_COVERAGE_MESSAGE)
        self.assertIn("unresolved cost record", notice)
        self.assertIn("next model request was not sent", notice)
        self.assertIn("administrator", notice)
        self.assertNotIn("exhausted", notice)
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

    async def test_metered_charge_requires_matching_usage_and_keeps_the_higher_amount(self):
        first = await self.admit("metered-usage")
        await first.close()
        async with self.sessions.begin() as db:
            request = await db.scalar(select(ProductInferenceRequest))
            usage = await db.get(InferenceUsage, request.request_key)
            request.status, request.reserved_usd = "completed", None
            usage.status, usage.cost_usd, usage.cost_status, usage.cost_source = "completed", "0.0002", "actual", "gateway"
            for field in ("id", "request_key", "session_id", "turn_id", "actor_id", "model", "provider_scope"):
                with self.subTest(join=field):
                    original = getattr(usage, field)
                    setattr(usage, field, "mismatch")
                    standing = await read_standing_budget(db, self.policy)
                    self.assertEqual(
                        (standing.coverage, standing.settled_usd,
                         standing.open_reservations_usd, standing.unknown_dispatched_count),
                        ("incomplete", Decimal(0), Decimal(0), 1),
                    )
                    setattr(usage, field, original)
            for request_cost, usage_cost, expected in (
                (None, "0.0002", Decimal("0.0002")),
                ("0", "0.0002", Decimal("0.0002")),
                ("0.0003", "0.0001", Decimal("0.0003")),
                ("0.0001", "0.0003", Decimal("0.0003")),
            ):
                with self.subTest(request_cost=request_cost, usage_cost=usage_cost):
                    request.cost_usd, request.cost_source = request_cost, "gateway"
                    usage.cost_usd = usage_cost
                    standing = await read_standing_budget(db, self.policy)
                    self.assertEqual(
                        (standing.coverage, standing.settled_usd, standing.committed_usd,
                         standing.unknown_dispatched_count),
                        ("complete", expected, expected, 0),
                    )
            request.cost_usd, usage.cost_status = "0", "missing"
            standing = await read_standing_budget(db, self.policy)
            self.assertEqual(
                (standing.coverage, standing.settled_usd, standing.unknown_dispatched_count),
                ("incomplete", Decimal(0), 1),
            )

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
            for reserved in ("NaN", "-1", "invalid", " "):
                row.reserved_usd = reserved
                projection = await read_standing_budget(db, self.policy)
                self.assertEqual(
                    (projection.coverage, projection.settled_usd,
                     projection.open_reservations_usd, projection.unknown_dispatched_count),
                    ("complete", Decimal("0.0001"), Decimal(0), 0), reserved,
                )
            row.reserved_usd = "0.000612"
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
        east, west = timezone(timedelta(hours=3)), timezone(timedelta(hours=-5))
        async with self.sessions.begin() as db:
            row = await db.scalar(select(ProductInferenceRequest))
            for offset, expected in ((-1, Decimal(0)), (0, Decimal("0.000612")),
                                     (1, Decimal("0.000612"))):
                created = start + timedelta(microseconds=offset)
                for label, since, created_at in (
                    ("utc", start, created.isoformat()),
                    ("east-since", start.astimezone(east), created.isoformat()),
                    ("east-created", start, created.astimezone(east).isoformat()),
                    ("west-created", start, created.astimezone(west).isoformat()),
                ):
                    with self.subTest(offset=offset, format=label):
                        row.created_at = created_at
                        projection = await read_standing_budget(db, budget(since=since))
                        self.assertEqual(projection.open_reservations_usd, expected)
                        self.assertEqual(projection.coverage, "complete")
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
            product_mode="existing", inference_acceptance=None, inference_budget=self.policy, model_timeout_seconds=300,
            model_routes=(InferenceRoute(alias="test", model="test-model", transport="litellm"),),
            models=["test"],
        )
        self.settings.route_for = lambda alias: next(
            route for route in self.settings.model_routes if route.alias == alias
        )
        self.service = ProductInferenceService(
            SimpleNamespace(settings=self.settings, tracer=trace.NoOpTracer()),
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
        with INFERENCE_ACTIVITY.set(activity):
            async with httpx.AsyncClient() as client:
                request = self.service.upstream_request(client, "responses", self.request().content, scope)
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
        with INFERENCE_ACTIVITY.set(activity):
            await InferenceUsageTransport(Broker(), require_admission=True).handle_async_request(
                httpx.Request("POST", "https://example.invalid/responses", json={"model": "test"})
            )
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
        with INFERENCE_ACTIVITY.set(activity):
            with self.assertRaises(InferenceAdmissionError):
                await transport.handle_async_request(request)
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
        with INFERENCE_ACTIVITY.set(activity):
            with patch.object(activity, "capture", return_value=capture), patch(
                "taskonaut.gateway_catalog.fetch_gateway_models", new=AsyncMock(return_value=("other",)),
            ), self.assertRaisesRegex(InferenceAdmissionError, "no longer available") as denied:
                await transport.handle_async_request(self.request())
        self.assertEqual(denied.exception.basis, "access_denied")
        self.assertIs(activity.admission_error, denied.exception)
        self.assertTrue(admission.unsent)
        admission.close.assert_awaited_once()
        underlying.handle_async_request.assert_not_awaited()

    async def test_unreachable_catalog_is_distinct_from_a_missing_model(self):
        from taskonaut.gateway_catalog import GatewayCatalogError

        with (
            patch("taskonaut.gateway_catalog.fetch_gateway_models", side_effect=GatewayCatalogError("private detail")),
            self.assertRaises(InferenceAdmissionError) as denied,
        ):
            await self.service.verify_gateway_model(SimpleNamespace(model="test"))
        self.assertEqual(denied.exception.basis, "catalog_unavailable")
        self.assertNotIn("private detail", str(denied.exception))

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
    @staticmethod
    def settings(route, policy):
        return SimpleNamespace(product_mode="existing", inference_acceptance=None, inference_budget=policy,
                               model_routes=(route,), models=[route.alias], model_timeout_seconds=300)

    async def test_real_wait_settlement_and_16384_responses_reservation(self):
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
                for index in range(3):
                    db.add(Session(id=f"session{index}", owner_id="actor", model="test", status="running",
                                   active_turn=f"turn{index}"))
                await db.flush()
                for index in range(3):
                    db.add(Turn(id=f"turn{index}", session_id=f"session{index}", actor_id="actor",
                                request_key=f"turn{index}", request_fingerprint="f", prompt="synthetic",
                                model="test", status="running", workflow_id=f"turn{index}"))
            policy = budget(output_limit=16384, max_cost_usd=Decimal("0.02"))
            quote = policy.reservation("test")
            self.assertEqual(quote, Decimal("0.016896"))
            route = InferenceRoute(alias="test", model="test-model", transport="litellm")
            settings = self.settings(route, policy)
            database = SimpleNamespace(
                tracer=trace.NoOpTracer(),
                sessions=sessions, settings=settings, _check_product_turn=AsyncMock(),
                scope_grants=AsyncMock(return_value=[]), acceptance=SimpleNamespace(authorize_reviewer=AsyncMock()),
            )
            service = ProductInferenceService(database, SimpleNamespace(
                taskonaut_separate_broker=False, taskonaut_runtime_role="standalone",
                max_agent_iterations=0, max_concurrent_model_requests=3,
                litellm_api_base="https://example.invalid/v1", litellm_api_key="synthetic",
            ), None)
            service.started = True
            service.model_route = lambda _scope: route
            released = asyncio.Event()
            async def release(_permit):
                released.set()
            service.slots = SimpleNamespace(capacity=3, acquire=AsyncMock(return_value=object()),
                release_async=AsyncMock(side_effect=release), ownership=lambda: (1, datetime.now(UTC).isoformat()))

            async def attempt(index):
                scope = SimpleNamespace(turn_id=f"turn{index}", session_id=f"session{index}", actor_id="actor",
                    model="test", surface="review", graph=None, grants=[], acceptance_review_id="review",
                    product_grant=SimpleNamespace(authority_version="v1"))
                activity = InferenceActivity(database, scope, f"activity{index}", logical_identity=f"activity{index}")
                request = httpx.Request("POST", "https://example.invalid/v1/responses",
                    headers={"authorization": "Bearer synthetic"}, json={"model": "test-model",
                        "max_output_tokens": 16384, "num_retries": 0, "disable_fallbacks": True},
                    extensions={"taskonaut_route": route})
                return await service.admit(request, activity.capture(request))

            first = await attempt(0)
            await first.close()
            released.clear()
            with patch("taskonaut.product_inference.BUDGET_HOLD_WAIT_SECONDS", 5), \
                 patch("taskonaut.product_inference.BUDGET_HOLD_POLL_SECONDS", 0.02):
                waiting = asyncio.create_task(attempt(1))
                await asyncio.wait_for(released.wait(), 2)
                self.assertFalse(waiting.done())
                async with sessions.begin() as db:
                    rows = (await db.execute(select(ProductInferenceRequest))).scalars().all()
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(Decimal(rows[0].reserved_usd), quote)
                    rows[0].status, rows[0].cost_usd, rows[0].cost_source = "completed", "0.001", "gateway"
                second = await asyncio.wait_for(waiting, 2)
                await second.close()
            async with sessions.begin() as db:
                rows = (await db.execute(select(ProductInferenceRequest))).scalars().all()
                self.assertEqual(len(rows), 2)
                self.assertEqual(len({row.logical_key for row in rows}), 2)
                current = next(row for row in rows if row.turn_id == "turn1")
                self.assertEqual(Decimal(current.reserved_usd), quote)
                current.status = "unknown"
            with self.assertRaises(InferenceAdmissionError) as caught:
                await attempt(2)
            self.assertEqual(caught.exception.basis, "standing_budget")
            async with sessions() as db:
                self.assertEqual(len((await db.execute(select(ProductInferenceRequest))).scalars().all()), 2)
                self.assertEqual(len((await db.execute(select(InferenceUsage))).scalars().all()), 2)
        finally:
            await engine.dispose()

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
                                     {"scope": "taskonaut-inference-budget"})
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
            settings = self.settings(route, budget())
            arrivals = 0
            ready = asyncio.Event()

            async def grants(*_args):
                nonlocal arrivals
                arrivals += 1
                if arrivals == 2:
                    ready.set()
                await asyncio.wait_for(ready.wait(), 5)
                return []

            database = SimpleNamespace(sessions=sessions, settings=settings, tracer=trace.NoOpTracer(), _check_product_turn=AsyncMock(),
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

            with patch("taskonaut.product_inference.BUDGET_HOLD_WAIT_SECONDS", 0):
                outcomes = await asyncio.wait_for(asyncio.gather(attempt(0), attempt(1)), 10)
            self.assertCountEqual(outcomes, ["admitted", "The inference budget is temporarily held by active requests."])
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
