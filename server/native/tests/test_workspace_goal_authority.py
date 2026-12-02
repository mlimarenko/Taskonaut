"""Registered workspace commands do not turn narrow goals into shell authority."""

import unittest

from taskonaut.contracts import Grant, RunScope
from taskonaut.goal_contracts import EngineeringGoalTerms, GoalContractSnapshot
from taskonaut.goals import Goals


class WorkspaceGoalAuthorityTests(unittest.TestCase):
    def scope(self, effects, *, target="workspace:session"):
        return RunScope(
            session_id="session", turn_id="turn", actor_id="actor", model="unused",
            goal_generation=1,
            goal_contract=GoalContractSnapshot(
                generation=1, session_id="session", objective="Run the pinned check",
                terms=EngineeringGoalTerms(
                    version=1, allowed_targets=(target,), allowed_effects=effects,
                    deadline=None, acceptance_phase="source",
                ),
            ),
        )

    def test_narrow_allowances_do_not_authorize_an_opaque_command(self):
        for effects in (("read",), ("read", "write"), ("write", "publish", "deploy", "delete")):
            with self.assertRaisesRegex(PermissionError, "all engineering effect allowances"):
                Goals.authorize_tool(
                    self.scope(effects), "workspace_command", {"path": ".", "argv": ["check"]}, [],
                )

    def test_complete_allowances_still_require_exact_workspace_and_scoped_path(self):
        effects = ("read", "write", "publish", "deploy", "delete")
        Goals.authorize_tool(self.scope(effects), "workspace_command", {"path": "project"}, [])
        with self.assertRaises(PermissionError):
            Goals.authorize_tool(
                self.scope(effects, target="workspace:other"), "workspace_command", {"path": "."}, [],
            )
        with self.assertRaises(PermissionError):
            Goals.authorize_tool(self.scope(effects), "workspace_command", {"path": "../outside"}, [])
        with self.assertRaises(PermissionError):
            Goals.authorize_tool(self.scope(effects), "shell", {"command": "check"}, [])

    def test_piping_lists_under_read_and_opaque_calls_require_all_goal_effects(self):
        from app.piping_mcp import MCP_OPERATION

        grant = Grant(id="piping-one", kind="piping", revision=1, credential="", read_only=False, policy={})
        target = f"grant:{grant.id}"
        listing = {"method": "tools/list"}
        reader = self.scope(("read",), target=target)
        admitted = Goals.authorize_tool(reader, MCP_OPERATION, listing, [grant], grant_id=grant.id)
        self.assertEqual((admitted.target, admitted.effect), (target, "read"))
        self.assertEqual(Goals.uncontracted_admission(reader, MCP_OPERATION, listing, grant_id=grant.id), admitted)

        request = {"method": "tools/call", "name": "provider-defined"}
        for effects in (("read", "write"), ("write", "publish", "deploy", "delete")):
            with self.assertRaisesRegex(PermissionError, "all engineering effect allowances"):
                Goals.authorize_tool(self.scope(effects, target=target), MCP_OPERATION,
                                     request, [grant], grant_id=grant.id)
        broad = self.scope(("read", "write", "publish", "deploy", "delete"), target=target)
        admitted = Goals.authorize_tool(broad, MCP_OPERATION, request, [grant], grant_id=grant.id)
        self.assertEqual((admitted.target, admitted.effect), (target, "write"))


class BrowserGoalAdmissionTests(unittest.TestCase):
    """A sealed browser policy admits its own tools and the evidence path."""

    def policy(self, *, allow_mutations=False):
        from taskonaut.acceptance_contracts import (
            BrowserAcceptancePolicy,
            BrowserAssertion,
        )

        return BrowserAcceptancePolicy(
            target_url="https://example.com/app",
            allowed_origins=("https://example.com",),
            scenario="Open the app and confirm the dashboard.",
            assertions=(BrowserAssertion(kind="url", expected="https://example.com/app"),),
            allow_mutations=allow_mutations,
        )

    def terms(self, *, target="workspace:session", effects=("read",), phase="research", policy=None):
        return EngineeringGoalTerms(
            version=1, allowed_targets=(target,), allowed_effects=effects,
            deadline=None, acceptance_phase=phase,
            acceptance_policy=policy if policy is not None else self.policy(),
        )

    def scope(self, terms):
        return RunScope(
            session_id="session", turn_id="turn", actor_id="actor", model="unused",
            goal_generation=1,
            goal_contract=GoalContractSnapshot(
                generation=1, session_id="session", objective="Verify the app",
                terms=terms,
            ),
        )

    def test_browser_policy_binds_with_workspace_target_and_read_allowance(self):
        Goals.bind_targets(self.terms(), "session", [])

    def test_browser_policy_requires_the_workspace_target_and_read_allowance(self):
        from fastapi import HTTPException

        with self.assertRaises(HTTPException):
            Goals.bind_targets(self.terms(target="workspace:other"), "session", [])
        with self.assertRaises(HTTPException):
            Goals.bind_targets(self.terms(effects=("write",)), "session", [])
        with self.assertRaises(HTTPException):
            Goals.bind_targets(self.terms(phase="source"), "session", [])
        with self.assertRaises(HTTPException):
            Goals.bind_targets(
                self.terms(effects=("read",), policy=self.policy(allow_mutations=True)), "session", [],
            )
        Goals.bind_targets(
            self.terms(effects=("read", "write"), policy=self.policy(allow_mutations=True)), "session", [],
        )

    def test_browser_action_effect_reads_the_validated_command(self):
        from taskonaut.browser import BrowserAction

        scope = self.scope(self.terms())
        for action in ("select", "back", "reload"):
            self.assertEqual(
                Goals.authorize_tool(
                    scope, "browser_action", {"command": BrowserAction(action=action)}, [],
                ).effect,
                "read",
                action,
            )
        with self.assertRaises(PermissionError):
            Goals.authorize_tool(
                scope, "browser_action", {"command": BrowserAction(action="click", selector="#submit")}, [],
            )

    def test_browser_tools_are_admitted_on_a_browser_contract(self):
        scope = self.scope(self.terms())
        for name in ("browser_open", "browser_read", "browser_assert", "save_artifact"):
            admission = Goals.authorize_tool(scope, name, {}, [])
            self.assertIsNotNone(admission, name)
            self.assertEqual(admission.target, "workspace:session")
            self.assertEqual(admission.effect, "read")
        navigation = Goals.authorize_tool(scope, "browser_action", {"command": {"action": "reload"}}, [])
        self.assertEqual(navigation.effect, "read")
        with self.assertRaises(PermissionError):
            Goals.authorize_tool(scope, "browser_action", {"command": {"action": "click"}}, [])
        with self.assertRaises(PermissionError):
            Goals.authorize_tool(scope, "browser_action", {}, [])
        mutating = self.scope(self.terms(effects=("read", "write"), policy=self.policy(allow_mutations=True)))
        self.assertEqual(
            Goals.authorize_tool(mutating, "browser_action", {"command": {"action": "click"}}, []).effect,
            "write",
        )
        with self.assertRaises(PermissionError):
            Goals.authorize_tool(
                self.scope(self.terms(target="workspace:other")), "browser_open", {}, [],
            )
        with self.assertRaises(PermissionError):
            Goals.authorize_tool(
                self.scope(self.terms(effects=("write",))), "browser_read", {}, [],
            )
