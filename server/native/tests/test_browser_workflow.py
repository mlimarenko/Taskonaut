"""The browser-only template keeps browser evidence and assertion-gated results."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from pydantic import ValidationError
from pydantic_ai.workspaces import WorkspaceRef

from taskonaut.acceptance_contracts import (
    BrowserAcceptancePolicy,
    BrowserArtifact,
    BrowserAssertion,
    BrowserViewport,
)
from taskonaut.agent_graph_contracts import AgentGraphDefinition, BuiltinToolRef
from taskonaut.browser_policy import (
    STATEFUL_ACTIONS,
    evaluate_assertions,
    for_scope,
    origin_key,
    prepared,
)
from taskonaut.browser_workflow import (
    BROWSER_TOOL_NAMES,
    BROWSER_WORKFLOW_ID,
    build_browser_workflow,
)
from taskonaut.goal_contracts import EngineeringGoalTerms


def _policy(**overrides) -> BrowserAcceptancePolicy:
    values = {
        "target_url": "https://example.com/app",
        "allowed_origins": ("https://example.com",),
        "scenario": "Open the app, sign in, and confirm the dashboard title.",
        "assertions": (
            BrowserAssertion(kind="url", expected="https://example.com/app"),
            BrowserAssertion(kind="text", expected="Dashboard"),
        ),
    }
    values.update(overrides)
    return BrowserAcceptancePolicy(**values)


def _scope(policy: BrowserAcceptancePolicy | None) -> SimpleNamespace:
    contract = SimpleNamespace(
        terms=SimpleNamespace(acceptance_policy=policy),
    ) if policy is not None else SimpleNamespace(terms=SimpleNamespace(acceptance_policy=None))
    return SimpleNamespace(
        session_id="session", workspace_key="scope", turn_id="turn",
        goal_contract=contract,
    )


class BrowserAcceptancePolicyTests(unittest.TestCase):
    def test_target_must_belong_to_the_declared_origins(self):
        with self.assertRaises(ValidationError):
            _policy(target_url="https://other.example/app")

    def test_target_and_origins_reject_credentials(self):
        with self.assertRaises(ValidationError):
            _policy(target_url="https://user:secret@example.com/app")
        with self.assertRaises(ValidationError):
            _policy(allowed_origins=("https://user:secret@example.com",))

    def test_viewport_is_bounded(self):
        with self.assertRaises(ValidationError):
            _policy(viewport=BrowserViewport(width=100, height=900))
        with self.assertRaises(ValidationError):
            _policy(viewport=BrowserViewport(width=1440, height=5000))

    def test_assertions_are_required(self):
        with self.assertRaises(ValidationError):
            _policy(assertions=())

    def test_policy_seals_into_the_goal_contract(self):
        terms = EngineeringGoalTerms.model_validate({
            "version": 1, "allowed_targets": (), "allowed_effects": ("read",),
            "deadline": None, "acceptance_phase": "research",
            "acceptance_policy": _policy().model_dump(mode="json"),
        })
        self.assertIsInstance(terms.acceptance_policy, BrowserAcceptancePolicy)
        restored = EngineeringGoalTerms.model_validate(terms.model_dump(mode="json"))
        self.assertEqual(restored, terms)

    def test_default_artifacts_are_the_canonical_screenshot(self):
        self.assertEqual(
            [(item.name, item.media_type) for item in _policy().artifacts],
            [("screenshot.png", "image/png")],
        )
        custom = _policy(artifacts=(
            BrowserArtifact(name="screenshot.png", media_type="image/png"),
            BrowserArtifact(name="console.txt", media_type="text/plain", min_bytes=4),
        ))
        self.assertEqual([item.name for item in custom.artifacts], ["screenshot.png", "console.txt"])

    def test_artifact_names_are_unique(self):
        with self.assertRaises(ValidationError):
            _policy(artifacts=(
                BrowserArtifact(name="screenshot.png", media_type="image/png"),
                BrowserArtifact(name="screenshot.png", media_type="image/png"),
            ))

    def test_url_assertions_must_stay_inside_the_declared_origins(self):
        with self.assertRaises(ValidationError):
            _policy(assertions=(
                BrowserAssertion(kind="url", expected="https://other.example/app"),
            ))


class BrowserPolicyTests(unittest.IsolatedAsyncioTestCase):
    def _reference(self) -> WorkspaceRef:
        return WorkspaceRef(provider="runner", id="synthetic")

    async def test_contract_policy_replaces_session_links(self):
        def forbidden():
            raise AssertionError("must not query links")

        database = SimpleNamespace(sessions=forbidden)
        policy = await for_scope(
            database, _scope(_policy()), self._reference(), starting=True,
        )
        self.assertEqual(policy.allowed_origins, (origin_key("https://example.com"),))

    async def test_contract_policy_can_withhold_mutations(self):
        policy = await for_scope(
            SimpleNamespace(sessions=lambda: _session()), _scope(_policy(allow_mutations=False)),
            self._reference(), starting=True,
        )
        self.assertFalse(any(action in STATEFUL_ACTIONS for action in policy.permitted_actions))
        self.assertIn("open", policy.permitted_actions)
        self.assertIn("screenshot", policy.permitted_actions)

    async def test_contract_viewport_reaches_the_prepared_policy(self):
        policy = await for_scope(
            SimpleNamespace(sessions=lambda: _session()),
            _scope(_policy(viewport=BrowserViewport(width=390, height=844))),
            self._reference(), starting=True,
        )
        self.assertEqual(policy.viewport, (390, 844))
        self.assertEqual(policy.dispatch_view()["viewport"], [390, 844])

    async def test_session_links_remain_the_fallback_without_a_contract(self):
        policy = await for_scope(
            SimpleNamespace(sessions=lambda: _session()), _scope(None), self._reference(), starting=False,
        )
        self.assertEqual(policy.allowed_origins, (origin_key("https://link.example"),))
        self.assertTrue(any(action in STATEFUL_ACTIONS for action in policy.permitted_actions))

    def test_prepared_keeps_stateful_actions_by_default(self):
        policy = prepared(self._reference(), _scope(None), origins=("https://example.com",))
        self.assertTrue(any(action in STATEFUL_ACTIONS for action in policy.permitted_actions))


class _Session:
    async def __aenter__(self):
        return SimpleNamespace(scalars=AsyncMock(return_value=SimpleNamespace(
            all=lambda: ["https://link.example"],
        )))

    async def __aexit__(self, *exc) -> bool:
        return False


def _session():
    return _Session()


class BrowserAssertionEvaluationTests(unittest.TestCase):
    def test_url_assertion_is_exact(self):
        assertion = BrowserAssertion(kind="url", expected="https://example.com/app")
        self.assertTrue(evaluate_assertions([assertion], "https://example.com/app", "", truncated=False)["passed"])
        self.assertFalse(
            evaluate_assertions([assertion], "https://example.com/app?x=1", "", truncated=False)["passed"],
        )

    def test_text_assertion_matches_the_snapshot(self):
        assertion = BrowserAssertion(kind="text", expected="Dashboard")
        result = evaluate_assertions([assertion], "https://example.com", "Welcome\nDashboard", truncated=False)
        self.assertTrue(result["passed"])
        self.assertEqual(result["assertions"], [
            {"kind": "text", "expected": "Dashboard", "passed": True},
        ])

    def test_truncated_snapshot_cannot_pass_a_text_assertion(self):
        assertion = BrowserAssertion(kind="text", expected="Dashboard")
        result = evaluate_assertions([assertion], "https://example.com", "Dashboard", truncated=True)
        self.assertFalse(result["passed"])
        self.assertTrue(result["truncated"])

    def test_empty_assertions_never_pass(self):
        self.assertFalse(evaluate_assertions([], "https://example.com", "", truncated=False)["passed"])


class BrowserWorkflowTests(unittest.TestCase):
    def test_template_uses_only_browser_evidence_and_question_tools(self):
        definition = build_browser_workflow("test")
        for node in definition.nodes:
            for tool in getattr(node, "tools", ()):
                self.assertIsInstance(tool, BuiltinToolRef)
                self.assertIn(tool.name, BROWSER_TOOL_NAMES)
        names = {
            tool.name for node in definition.nodes for tool in getattr(node, "tools", ())
            if isinstance(tool, BuiltinToolRef)
        }
        self.assertIn("browser_open", names)
        self.assertIn("browser_read", names)
        self.assertIn("browser_action", names)
        self.assertIn("browser_assert", names)
        self.assertIn("save_artifact", names)
        self.assertNotIn("shell", names)
        self.assertNotIn("write_file", names)
        self.assertFalse(any(name.startswith("gitlab_") for name in names))

    def test_result_requires_passed_assertions_and_declared_artifacts(self):
        definition = build_browser_workflow("test")
        contract = definition.result_contract
        self.assertIsNotNone(contract)
        assert contract is not None
        self.assertEqual(contract.predicate, 'outputs["assertions_passed"] is True')
        self.assertEqual(contract.required_artifacts, ())
        self.assertEqual(contract.terminal_edges, (
            "navigate-blocked", "verify-passed", "verify-failed", "verify-blocked",
        ))

    def test_template_carries_no_task_data(self):
        definition = build_browser_workflow("test", deadline_seconds=900)
        self.assertEqual(definition.id, BROWSER_WORKFLOW_ID)
        self.assertEqual(definition.limits.deadline_seconds, 900)
        self.assertEqual(definition.entry_node_id, "navigate")
        for node in definition.nodes:
            self.assertNotIn("https://example.com", node.instructions)
            self.assertNotIn("Dashboard", node.instructions)

    def test_definition_round_trips_through_json(self):
        definition = build_browser_workflow("test")
        restored = AgentGraphDefinition.model_validate(definition.model_dump(mode="json"))
        self.assertEqual(restored, definition)

    def test_minimum_deadline_is_enforced(self):
        with self.assertRaises(ValueError):
            build_browser_workflow("test", deadline_seconds=60)


if __name__ == "__main__":
    unittest.main()
