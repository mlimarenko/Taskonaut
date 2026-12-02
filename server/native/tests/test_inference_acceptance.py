"""Finite qualification accepts useful outputs without relaxing its quote or wire."""

import hashlib
import json
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from pydantic import ConfigDict, ValidationError, create_model
from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.usage import RunUsage, UsageLimits

from taskonaut.inference_acceptance import InferenceAcceptance
from taskonaut.request_limits import UnlimitedModelRequests


class InferenceAcceptanceTests(unittest.TestCase):
    def policy(self, **changes):
        now = datetime.now(UTC)
        values = {
            "id": uuid4(),
            "selection": {"model": "deepseek-flash", "effort": None},
            "deployment_id": uuid4(),
            "started_at": now - timedelta(minutes=1),
            "expires_at": now + timedelta(hours=1),
            "request_limit": 20,
            "output_limit": 1024,
            "request_bytes": 1024,
            "max_input_tokens": 4096,
            # Synthetic fixture tariffs, not a quote for the installed gateway.
            "input_usd_per_million": Decimal("0.25"),
            "output_usd_per_million": Decimal("0.42"),
            "max_cost_usd": Decimal(1),
        }
        return InferenceAcceptance.model_validate({**values, **changes})

    def wire(self, policy, output):
        return {
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "QA"}]}],
            "max_output_tokens": output,
            "num_retries": 0,
            "disable_fallbacks": True,
            "metadata": {"taskonaut_acceptance_id": str(policy.id)},
        }

    def test_optional_turn_limit_preserves_legacy_canonical_policy(self):
        policy = self.policy()
        legacy = create_model(
            "LegacyAcceptance", __config__=ConfigDict(extra="forbid", frozen=True),
            **{name: (field.annotation, field) for name, field in InferenceAcceptance.model_fields.items()
               if name != "turn_request_limit"},
        ).model_validate(policy.model_dump())
        snapshot = legacy.model_dump(mode="json")
        raw = json.dumps(snapshot, sort_keys=True, separators=(",", ":"))
        explicit = InferenceAcceptance.model_validate({**snapshot, "turn_request_limit": None})
        self.assertEqual(policy.model_dump(mode="json"), snapshot)
        self.assertEqual(explicit.model_dump(mode="json"), snapshot)
        self.assertIsNone(snapshot["selection"]["effort"])
        self.assertEqual(policy.policy_digest, hashlib.sha256(raw.encode()).hexdigest())
        self.assertEqual(explicit.policy_digest, policy.policy_digest)
        self.assertNotEqual(self.policy(turn_request_limit=8).policy_digest, policy.policy_digest)
        changed = InferenceAcceptance.model_validate({**snapshot, "turn_request_limit": 8})
        self.assertNotEqual(changed.policy_digest, policy.policy_digest)
        for value in (0, -1, 101, True, 1.5, "8"):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                self.policy(turn_request_limit=value)

    def test_structured_output_has_an_explicit_finite_ceiling(self):
        policy = self.policy()
        policy.validate_wire("deepseek-flash", self.wire(policy, 1024), 256, datetime.now(UTC).isoformat())
        with self.assertRaises(ValidationError):
            self.policy(output_limit=1025)
        with self.assertRaises(ValueError):
            policy.validate_wire(
                "deepseek-flash", self.wire(policy, 1025), 256, datetime.now(UTC).isoformat()
            )

    def test_existing_smaller_policy_does_not_gain_a_larger_wire_allowance(self):
        policy = self.policy(output_limit=128)
        policy.validate_wire("deepseek-flash", self.wire(policy, 128), 256, datetime.now(UTC).isoformat())
        with self.assertRaises(ValueError):
            policy.validate_wire("deepseek-flash", self.wire(policy, 129), 256, datetime.now(UTC).isoformat())
        larger = InferenceAcceptance.model_validate({**policy.model_dump(), "output_limit": 1024})
        self.assertNotEqual(policy.policy_digest, larger.policy_digest)

    def test_entire_larger_output_allowance_must_fit_the_frozen_quote(self):
        policy = self.policy()
        self.assertEqual(policy.reserved_cost_usd, Decimal("0.0290816"))
        self.assertEqual(self.policy(turn_request_limit=8).reserved_cost_usd, policy.reserved_cost_usd)
        with self.assertRaises(ValidationError):
            self.policy(max_cost_usd=Decimal("0.02"))
        with self.assertRaises(ValidationError):
            self.policy(turn_request_limit=8, max_cost_usd=Decimal("0.02"))

    def test_larger_output_does_not_relax_other_wire_controls(self):
        policy = self.policy()
        for change in (
            {"num_retries": 1},
            {"disable_fallbacks": False},
            {"max_output_tokens": 0},
            {"metadata": {"taskonaut_acceptance_id": str(uuid4())}},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                policy.validate_wire(
                    "deepseek-flash",
                    {**self.wire(policy, 1024), **change},
                    256,
                    datetime.now(UTC).isoformat(),
                )

class AcceptanceSdkLimitTests(unittest.IsolatedAsyncioTestCase):
    async def test_global_sdk_limit_and_unpatched_replay_limit_remain_unchanged(self):
        policy = InferenceAcceptanceTests().policy(request_limit=45, turn_request_limit=8)
        capability = UnlimitedModelRequests(SimpleNamespace(inference_acceptance=policy))
        limits = UsageLimits(request_limit=100)
        await capability.for_run(SimpleNamespace(usage_limits=limits))
        self.assertEqual(limits.request_limit, 45)
        limits.check_before_request(RunUsage(requests=24))
        with self.assertRaises(UsageLimitExceeded):
            limits.check_before_request(RunUsage(requests=45))


if __name__ == "__main__":
    unittest.main()
