"""Deterministic host transient boundary: safe preflight retry only."""

import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from importlib.util import find_spec
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import test_youtrack_tracker_chain as tracker
from pydantic_ai.exceptions import ToolFailed
from sqlalchemy import select
from test_host_connector_invocation import HostConnectorFixture

from taskonaut.agent_graph_contracts import DeterministicNode, LiteralBinding
from taskonaut.connections import scoped_operation_name
from taskonaut.connector_effects import load_evidence
from taskonaut.models import Effect
from taskonaut.product_connector_execution import HostRefusal, HostTransient

ORIGINAL_ASYNC_CLIENT = httpx.AsyncClient


def saved_http(respond):
    return patch(
        "app.integrations.youtrack.httpx.AsyncClient",
        side_effect=lambda **kw: ORIGINAL_ASYNC_CLIENT(transport=httpx.MockTransport(respond), **kw),
    )


def gitlab_http(respond):
    return patch(
        "app.integrations.gitlab.httpx.AsyncClient",
        side_effect=lambda **kw: ORIGINAL_ASYNC_CLIENT(transport=httpx.MockTransport(respond), **kw),
    )


class TransientHostFixture(tracker.WorkFixture):
    def host(self, operation, args, visit):
        return replace(super().host(operation, args, visit), retry_enabled=True)

    def runtime(self):
        return patch("taskonaut.runtime.current",
                     return_value=SimpleNamespace(product_connections=self.service))

    async def effect(self, operation):
        name = scoped_operation_name("youtrack", self.grant.id, operation)
        async with self.database.sessions() as db:
            row = (await db.scalars(select(Effect).where(Effect.tool_name == name))).one()
            return row.state, load_evidence(self.database, row)


class TransientLookupTests(TransientHostFixture):
    async def test_select_only_lookup_503_stays_retryable_without_settling(self):
        requests = []

        def respond(request):
            requests.append((request.method, request.url.path))
            return httpx.Response(503, headers={"Retry-After": "7"}, text="private provider detail")

        args = {"query": "needle", "create_if_missing": False}
        host = self.host("youtrack_issue_find_or_create", args, 1)
        with saved_http(respond), self.assertRaises(HostTransient) as caught:
            await self.service.execution.tool(
                self.scope, self.grant, "youtrack_issue_find_or_create", args, host_invocation=host,
            )
        error = caught.exception
        self.assertEqual((error.category, error.status_code, error.retry_after),
                         ("server_error", 503, 7))
        self.assertEqual(str(error), "Operation failed.")
        self.assertNotIn("private provider detail", str(error))
        self.assertEqual([method for method, _ in requests], ["GET"])
        state, evidence = await error.effect.retained_state()
        self.assertEqual(
            (state, evidence.phase, evidence.dispatch, evidence.observations,
             evidence.readbacks, evidence.progress, evidence.acknowledgement, evidence.host_result),
            ("pending", "reserved", None, [], [], [], None, None),
        )

    async def test_lookup_503_without_retry_enabled_preserves_existing_failure(self):
        args = {"query": "needle", "create_if_missing": False}
        host = replace(self.host("youtrack_issue_find_or_create", args, 1), retry_enabled=False)
        with (saved_http(lambda request: httpx.Response(503, headers={"Retry-After": "9"})),
              self.assertRaises(ToolFailed) as caught):
            await self.service.execution.tool(
                self.scope, self.grant, "youtrack_issue_find_or_create", args, host_invocation=host,
            )
        self.assertNotIsInstance(caught.exception, HostTransient)
        state, evidence = await self.effect("youtrack_issue_find_or_create")
        self.assertEqual((state, evidence.phase), ("pending", "reserved"))
        self.assertEqual(evidence.observations[-1].outcome, "unknown")

    async def test_invalid_input_is_refused_before_the_transient_boundary(self):
        args = {"query": {"private": "argument"}}
        host = self.host("youtrack_issue_find_or_create", args, 1)
        with (patch("app.integrations.youtrack.httpx.AsyncClient", side_effect=AssertionError("provider")),
              self.assertRaises(HostRefusal) as caught):
            await self.service.execution.tool(
                self.scope, self.grant, "youtrack_issue_find_or_create", args, host_invocation=host,
            )
        self.assertEqual(caught.exception.reason, "invalid_arguments")
        self.assertNotIsInstance(caught.exception, HostTransient)

    async def test_post_write_readback_503_is_unknown_and_not_retried(self):
        calls = []

        def respond(request):
            path = request.url.path.removeprefix("/api/")
            calls.append((request.method, path))
            if path == f"admin/projects/{tracker.PROJECT}/issues" and request.method == "GET":
                return httpx.Response(200, json=[])
            if path == f"admin/projects/{tracker.PROJECT}/customFields" and request.method == "GET":
                return httpx.Response(200, json=[])
            if path == "issues" and request.method == "POST":
                return httpx.Response(200, json={**tracker.issue(), "summary": "Absent phrase"})
            if path == f"issues/{tracker.ISSUE}" and request.method == "GET":
                return httpx.Response(503, headers={"Retry-After": "11"})
            raise AssertionError(f"Unexpected path {request.method} {path}")

        args = {"query": "Absent phrase", "summary": "Absent phrase"}
        host = self.host("youtrack_issue_find_or_create", args, 1)
        with saved_http(respond), self.assertRaises(ToolFailed) as caught:
            await self.service.execution.tool(
                self.scope, self.grant, "youtrack_issue_find_or_create", args, host_invocation=host,
            )
        self.assertNotIsInstance(caught.exception, HostTransient)
        self.assertEqual(sum(method == "POST" for method, _ in calls), 1)
        self.assertIn(("GET", f"issues/{tracker.ISSUE}"), calls)
        state, evidence = await self.effect("youtrack_issue_find_or_create")
        self.assertEqual(state, "pending")
        self.assertEqual(evidence.phase, "dispatch_claimed")
        self.assertIsNotNone(evidence.dispatch)
        self.assertEqual(evidence.observations[-1].outcome, "unknown")


class TransientReadFixture(TransientHostFixture):
    async def admit(self):
        self.database.settings.installation_id = "qa-taskonaut"
        self.database.settings.youtrack_claim_grant = self.grant.id
        self.grant, = await tracker.catalog_grants(self.service, "actor", tracker.INSTANCE)
        self.scope = replace(self.scope, grants=[self.grant])
        read = DeterministicNode(
            id="fetch", label="Read", operation="youtrack_issue_read", grant_id=self.grant.id,
            inputs={"issue_id": LiteralBinding(value=tracker.READABLE)},
            outputs=("issue",), outcomes=("success",),
        )
        following = DeterministicNode(
            id="next", label="Next", operation="youtrack_issue_read", grant_id=self.grant.id,
            inputs={"issue_id": LiteralBinding(value=tracker.READABLE)},
            outputs=("issue",), outcomes=("success",),
        )
        await self.admit_chain(read, following)


class TransientReadTests(TransientReadFixture):
    async def test_read_503_is_transient_and_bounds_retry_after(self):
        args = {"issue_id": tracker.READABLE}
        host = self.host("youtrack_issue_read", args, 1)
        with (saved_http(lambda request: httpx.Response(
                503, headers={"Retry-After": "999999"}, text="private provider detail")),
              self.assertRaises(HostTransient) as caught):
            await self.service.execution.tool(
                self.scope, self.grant, "youtrack_issue_read", args, host_invocation=host,
            )
        error = caught.exception
        self.assertEqual((error.category, error.status_code, error.retry_after),
                         ("server_error", 503, 86401))
        self.assertIsNone(error.effect)
        self.assertNotIn("private provider detail", str(error))

    async def test_invalid_retry_after_header_is_not_preserved(self):
        args = {"issue_id": tracker.READABLE}
        host = self.host("youtrack_issue_read", args, 1)
        with (saved_http(lambda request: httpx.Response(503, headers={"Retry-After": "later"})),
              self.assertRaises(HostTransient) as caught):
            await self.service.execution.tool(
                self.scope, self.grant, "youtrack_issue_read", args, host_invocation=host,
            )
        self.assertIsNone(caught.exception.retry_after)

    async def test_typed_transport_failures_are_transient(self):
        args = {"issue_id": tracker.READABLE}
        host = self.host("youtrack_issue_read", args, 1)
        cases = (
            ("timeout", lambda request: (_ for _ in ()).throw(httpx.ReadTimeout("private", request=request))),
            ("network", lambda request: (_ for _ in ()).throw(httpx.ConnectError("private", request=request))),
        )
        for category, fail in cases:
            with self.subTest(category=category), \
                    saved_http(lambda request, fail=fail: fail(request)), \
                    self.assertRaises(HostTransient) as caught:
                await self.service.execution.tool(
                    self.scope, self.grant, "youtrack_issue_read", args, host_invocation=host,
                )
            error = caught.exception
            self.assertEqual((error.category, error.status_code, error.retry_after),
                             (category, None, None))
            self.assertIsNone(error.effect)


@unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
class TransientClaimTests(TransientHostFixture):
    async def preclaim(self):
        with self.runtime():
            await self.select_issue()
        self.assertEqual(self.scope.graph.node_id, "claim")
        return self.scope.graph.visit

    async def test_pre_claim_503_maps_tracker_status_without_settling(self):
        from agent_workspace.youtrack.transport import TrackerError

        visit = await self.preclaim()
        calls = []

        def request(method, url, params, body):
            calls.append((method, url))
            raise TrackerError("private-provider-detail", http_status=503)

        args = {"issue_id": tracker.ISSUE}
        host = self.host("youtrack_issue_claim", args, visit)
        with (patch("agent_workspace.youtrack.transport.http_transport", return_value=request),
              self.assertRaises(HostTransient) as caught):
            await self.service.execution.tool(
                self.scope, self.grant, "youtrack_issue_claim", args, host_invocation=host,
            )
        error = caught.exception
        self.assertEqual((error.category, error.status_code, error.retry_after),
                         ("server_error", 503, None))
        self.assertNotIn("private-provider-detail", str(error))
        self.assertEqual(calls, [("GET", f"/api/issues/{tracker.ISSUE}")])
        state, evidence = await error.effect.retained_state()
        self.assertEqual(
            (state, evidence.phase, evidence.dispatch, evidence.observations,
             evidence.progress, evidence.acknowledgement),
            ("pending", "reserved", None, [], [], None),
        )

    async def test_retry_expiring_during_preflight_cannot_post(self):
        visit = await self.preclaim()
        start = datetime.now(UTC)
        calls = []

        def request(method, url, params, body):
            calls.append(method)
            clock.now.return_value = start + timedelta(seconds=10)
            return {**tracker.issue(), "created": 1, "customFields": [
                {"name": name, "value": {"name": "Open"} if name == "State" else None,
                 "projectCustomField": {"field": {"id": name}}}
                for name in ("State", "Agent", "Agent Host", "Agent Session")
            ]}

        args = {"issue_id": tracker.ISSUE}
        host = replace(self.host("youtrack_issue_claim", args, visit), retry_deadline=start + timedelta(seconds=5))
        with (patch("agent_workspace.youtrack.transport.http_transport", return_value=request),
              patch("taskonaut.product_connector_execution.datetime", wraps=datetime) as clock,
              self.assertRaises(PermissionError)):
            clock.now.return_value = start
            await self.service.execution.tool(self.scope, self.grant, "youtrack_issue_claim", args,
                                              host_invocation=host)
        self.assertEqual(calls, ["GET"])

    async def test_post_dispatch_claim_503_never_retries(self):
        from agent_workspace.youtrack.transport import TrackerError

        visit = await self.preclaim()
        state = {"State": {"name": "Open"}, "Agent": None, "Agent Host": None, "Agent Session": None}
        writes = []
        path = f"/api/issues/{tracker.ISSUE}"

        def request(method, url, params, body):
            if method == "GET":
                if url == "/api/issues" or url == path + "/comments":
                    return []
                self.assertEqual(url, path)
                return {**tracker.issue(), "created": 1, "updated": 10, "customFields": [
                    {"name": name, "value": value, "projectCustomField": {"field": {"id": name}}}
                    for name, value in state.items()
                ]}
            writes.append((method, url))
            raise TrackerError("private-provider-detail", http_status=503)

        args = {"issue_id": tracker.ISSUE}
        host = self.host("youtrack_issue_claim", args, visit)
        with (patch("agent_workspace.youtrack.transport.http_transport", return_value=request),
              self.assertRaises(ToolFailed) as caught):
            await self.service.execution.tool(
                self.scope, self.grant, "youtrack_issue_claim", args, host_invocation=host,
            )
        self.assertNotIsInstance(caught.exception, HostTransient)
        self.assertEqual(writes, [("POST", path + "/comments")])
        self.assertNotIn("private-provider-detail", str(caught.exception))
        state, evidence = await self.effect("youtrack_issue_claim")
        self.assertEqual(state, "pending")
        self.assertEqual(evidence.phase, "dispatch_claimed")
        self.assertIsNotNone(evidence.dispatch)
        self.assertEqual(evidence.observations[-1].outcome, "unknown")


class TransientGitLabHostTests(HostConnectorFixture):
    async def test_host_read_transport_failure_makes_one_attempt(self):
        attempts = []

        def respond(request):
            attempts.append(request)
            raise httpx.ReadTimeout("private-provider-detail", request=request)

        args = {}
        host = replace(self.identity("gitlab_projects", args), retry_enabled=True)
        with gitlab_http(respond), self.assertRaises(HostTransient) as caught:
            await self.service.execution.tool(
                self.scope, self.grant, "gitlab_projects", args, host_invocation=host,
            )
        self.assertEqual(len(attempts), 1)
        error = caught.exception
        self.assertEqual((error.category, error.status_code, error.retry_after),
                         ("timeout", None, None))
        self.assertNotIn("private-provider-detail", str(error))

    async def test_host_503_preserves_retry_after_and_does_not_multiply_attempts(self):
        attempts = []

        def respond(request):
            attempts.append(request)
            return httpx.Response(503, headers={"Retry-After": "4"}, text="private provider detail")

        args = {}
        host = replace(self.identity("gitlab_projects", args), retry_enabled=True)
        with gitlab_http(respond), self.assertRaises(HostTransient) as caught:
            await self.service.execution.tool(
                self.scope, self.grant, "gitlab_projects", args, host_invocation=host,
            )
        self.assertEqual(len(attempts), 1)
        error = caught.exception
        self.assertEqual((error.category, error.status_code, error.retry_after),
                         ("server_error", 503, 4))
        self.assertNotIn("private provider detail", str(error))


if __name__ == "__main__":
    unittest.main()
