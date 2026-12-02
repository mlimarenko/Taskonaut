"""GitHub repository routing must not infer an account from a shared repository."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.connector_errors import ConnectorError
from fastapi import HTTPException
from pydantic_ai.exceptions import ToolFailed
from taskonaut.contracts import Grant, RunScope
from taskonaut.github_workflow_types import RepositoryTarget
from taskonaut.product_continuation_workspace import ProductWorkspaceCompatibility
from taskonaut.product_github_routing import resolve_grant


class InstanceRoutingTests(unittest.IsolatedAsyncioTestCase):
    def test_private_environment_requires_one_selected_grant_for_its_repository(self):
        private = {"clone_access": "private", "repository_id": 12}
        grants = [
            Grant(id=account, kind="github", revision=1, credential="", policy={"product": {"repository_id": 12}})
            for account in ("reader", "writer")
        ]
        authorize = ProductWorkspaceCompatibility.authorize_project_grants
        for selections in ([], grants):
            with self.assertRaises(HTTPException):
                authorize(private, selections)
        for account in grants:
            authorize(private, [account])
        authorize({**private, "clone_access": "public"}, [])

    async def test_shared_repository_requires_exact_selected_grant(self):
        grants = [
            Grant(id=identity, kind="github", revision=1, credential="", policy={"product": {"repository_id": 12}})
            for identity in ("first", "second")
        ]
        scope = RunScope(session_id="s", turn_id="t", actor_id="a", model="m", grants=grants)
        calls = []

        class GitHub:
            def for_instance(self, instance_id):
                calls.append(instance_id)

                class Bound:
                    def target(self, value):
                        if value not in (12, "owner/repo"):
                            raise ConnectorError("not selected")
                        return 12

                return Bound()

        class Service:
            connectors = SimpleNamespace(github=GitHub())

            async def check(self, actual_scope, grant):
                self.assert_scope(actual_scope, grant)

            def assert_scope(self, actual_scope, grant):
                if actual_scope is not scope or grant not in scope.grants:
                    raise AssertionError("unadmitted grant")

            async def instance_id_for_grant(self, grant):
                return grant.id

        async def local(function, *args, **kwargs):
            return function(*args, **kwargs)

        with patch("taskonaut.product_github_routing.source_database", local):
            with self.assertRaises(ToolFailed):
                await resolve_grant(Service(), scope, grants, RepositoryTarget(repository_id=12), "get_file", writing=False)
            self.assertEqual(calls, [])
            selected = await resolve_grant(Service(), scope, grants[:1], RepositoryTarget(repository_id=12), "get_file", writing=False)
            self.assertIs(selected, grants[0])
            self.assertEqual(calls, ["first"])
            with self.assertRaises(ToolFailed):
                await resolve_grant(Service(), scope, grants, RepositoryTarget(repository="owner/repo"), "get_file", writing=False)
            with self.assertRaises(ToolFailed):
                await resolve_grant(Service(), scope, grants[:1], RepositoryTarget(repository="owner/other"), "get_file", writing=False)
            with self.assertRaises(ToolFailed):
                await resolve_grant(Service(), scope, grants[:1], RepositoryTarget(repository_id=12), "get_file", writing=True)
            with self.assertRaises(ToolFailed):
                await resolve_grant(Service(), scope, grants[:1],
                                    RepositoryTarget(repository_id=12, repository="owner/other"),
                                    "get_file", writing=False)
