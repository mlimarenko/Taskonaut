"""A saved computer resolves its exact identity before any transport."""

import unittest
from types import SimpleNamespace

from pydantic_ai.workspaces import WorkspaceUnavailableError

from taskonaut.runner_capacity import RunnerCapacity
from taskonaut.runner_contracts import RunnerBinding, RunnerScope

SCOPE = RunnerScope(actor_id="actor", workspace_key="a" * 64)
OTHER = RunnerScope(actor_id="actor", workspace_key="b" * 64)


def binding(scope, workspace_id="workspace"):
    return RunnerBinding(runner_id=workspace_id, scope=scope, storage_id="store",
                         image="runner@sha256:" + "a" * 64, source_sha="b" * 40, helpers_sha256="c" * 64,
                         shell_url=f"http://{workspace_id}.internal", desktop_url=None)


class RunnerBindingPreflightTests(unittest.TestCase):
    def test_exact_single_binding_is_selected(self):
        settings = SimpleNamespace(runner_bindings=[binding(OTHER, "other"), binding(SCOPE)])
        self.assertEqual(RunnerCapacity.configured(settings, SCOPE, "workspace:store").workspace_id, "workspace:store")

    def test_missing_binding_is_refused(self):
        settings = SimpleNamespace(runner_bindings=[binding(OTHER, "other")])
        with self.assertRaises(WorkspaceUnavailableError):
            RunnerCapacity.configured(settings, SCOPE, "workspace:store")

    def test_ambiguous_binding_is_refused(self):
        settings = SimpleNamespace(runner_bindings=[binding(SCOPE), binding(SCOPE)])
        with self.assertRaises(WorkspaceUnavailableError):
            RunnerCapacity.configured(settings, SCOPE, "workspace:store")
