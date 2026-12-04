"""Planfix read connector: verified scope, exact request shapes and fail-closed reads.

Fixture constants and request bodies follow Planfix REST 1.8.6:
``help.planfix.com/restapidocs/swagger.json``. Project filter is type 5
(``equal``, integer project number), task-name filter is type 8 (``equal``,
string substring), and comment ordering uses the capitalised ``Asc`` direction.
"""

import json
import unittest
from unittest.mock import patch

import httpx
from app.connector_errors import ConnectorError
from app.connectors import PROVIDERS, RETRY_SAFE_READS, SCOPED_ADAPTERS, TOOLS
from app.planfix import (
    COMMENT_FIELDS,
    COMMENT_OPERATION,
    READS,
    SOURCE_KINDS,
    TASK_FIELDS,
    TASK_LIST_FIELDS,
    Planfix,
    PlanfixConnection,
    _latest_revision,
    _revision,
    planfix_connection,
    source_capture,
)
from pydantic import ValidationError

BASE = "https://acme.planfix.com/rest"
TOKEN = "planfix-secret-token"
PROJECT = 7
FOREIGN_PROJECT = 8
INSTANCE = "synthetic-instance"
REAL_ASYNC_CLIENT = httpx.AsyncClient


def credentials(**overrides):
    value = {
        "base_url": BASE,
        "token": TOKEN,
        "project_numbers": [PROJECT],
        "kind": "personal",
    }
    value.update(overrides)
    return value


def task(**overrides):
    value = {
        "id": 5,
        "name": "Support request",
        "description": "Needs help",
        "project": {"id": PROJECT},
        "status": {"id": 2, "name": "In progress"},
        "priority": "Urgent",
        "assigner": {"id": "user:1", "name": "Alex"},
        "assignees": {"users": [{"id": "user:1", "name": "Alex"}], "groups": []},
        "dateTime": {"datetime": "2026-12-01T10:00Z"},
        "dateOfLastUpdate": {"datetime": "2026-12-02T10:00Z"},
        "isDeleted": False,
    }
    value.update(overrides)
    return value


def comment(**overrides):
    value = {
        "id": 11,
        "description": "Text comment",
        "dateTime": {"datetime": "2026-12-01T11:00Z"},
        "owner": {"id": "user:1", "name": "Alex"},
        "task": {"id": 5},
        "project": {"id": PROJECT},
        "type": "Comment",
        "fromType": "None",
        "isDeleted": False,
        "isHidden": False,
        "isPinned": False,
    }
    value.update(overrides)
    return value


def json_response(payload, *, status=200, headers=None):
    def respond(_request):
        return httpx.Response(status, json=payload, headers=headers)

    return respond


class ControlledPlanfix:
    """One controlled provider response per request; the caller queues each one."""

    def __init__(self):
        self.responses = []
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        item = self.responses.pop(0)
        return item(request)


class FakeConnectors:
    def __init__(self, value):
        self.value = value
        self.guards = []

    async def credentials(self, instance_id):
        return self.value

    def instance(self, instance_id):
        return {"generation": 3}

    def allowed(self, name, run=None, *, instance_id):
        return True

    def guard(self, name, run, generation, *, instance_id):
        self.guards.append((name, generation, instance_id))


def client_factory(provider):
    def factory(**kwargs):
        return REAL_ASYNC_CLIENT(transport=httpx.MockTransport(provider), **kwargs)

    return factory


class PlanfixConnectionTests(unittest.TestCase):
    def test_rejects_unpinned_endpoints_credentials_and_scope(self):
        rejected = [
            credentials(base_url="http://acme.planfix.com/rest"),
            credentials(base_url="https://acme.planfix.com/api"),
            credentials(base_url="https://acme.planfix.com/rest?tenant=1"),
            credentials(base_url="https://acme.planfix.com/rest#frag"),
            credentials(base_url="https://acme.planfix.com:443/rest"),
            credentials(base_url="https://planfix.com/rest"),
            credentials(base_url="https://acme.planfix.com.evil.test/rest"),
            credentials(base_url="https://evil.test/acme.planfix.com/rest"),
            credentials(base_url="https://acme.planfix.com/rest/../rest"),
            credentials(token=""),
            credentials(token="with space"),
            credentials(token="bearer"),
            credentials(project_numbers=[]),
            credentials(project_numbers=[0]),
            credentials(project_numbers=[-1]),
            credentials(project_numbers=[True]),
            credentials(project_numbers=[7.0]),
            credentials(project_numbers=[PROJECT, PROJECT]),
            credentials(account_scope="full"),
            credentials(write=None),
            credentials(write=1),
            credentials(write="true"),
            credentials(write=True, project_numbers=[PROJECT, FOREIGN_PROJECT]),
        ]
        for value in rejected:
            with self.subTest(value=value):
                with self.assertRaises(ConnectorError) as caught:
                    planfix_connection(value)
                self.assertEqual(caught.exception.code, "invalid_configuration")
                self.assertIs(caught.exception.dispatched, False)

    def test_accepts_one_account_root_and_sorts_its_projects(self):
        selected = planfix_connection(
            credentials(base_url="https://ACME.planfix.com/rest/", project_numbers=[PROJECT, 3]),
        )
        self.assertEqual(selected.base_url, BASE)
        self.assertEqual(selected.project_numbers, (3, PROJECT))
        self.assertEqual(selected.token, TOKEN)
        self.assertFalse(selected.write)
        self.assertNotIn(TOKEN, repr(selected))
        self.assertIsInstance(selected, PlanfixConnection)

    def test_accepts_strict_single_project_write_consent(self):
        selected = planfix_connection(credentials(write=True))
        self.assertTrue(selected.write)
        self.assertEqual(selected.project_numbers, (PROJECT,))
        self.assertNotIn(TOKEN, repr(selected))
        self.assertFalse(planfix_connection(credentials(write=False)).write)

    def test_enrollment_body_and_settings_keep_strict_integer_projects(self):
        from app.connectors import connection_settings

        from taskonaut.product_connections import PlanfixTokenConnection

        body = PlanfixTokenConnection(base_url=BASE, project_numbers=[PROJECT], token=TOKEN)
        selected = planfix_connection({
            "base_url": body.base_url,
            "project_numbers": body.project_numbers,
            "token": body.token.get_secret_value(),
            "kind": "personal",
        })
        self.assertEqual(selected.project_numbers, (PROJECT,))
        self.assertEqual(connection_settings("planfix", credentials()),
                         {"base_url": BASE, "project_numbers": [PROJECT]})
        for invalid in ([], ["7"], [True]):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                PlanfixTokenConnection(base_url=BASE, project_numbers=invalid, token=TOKEN)

    def test_project_and_task_ids_reject_bool_and_float_disguises(self):
        cases = [
            ("planfix_task_search", {"project_id": True}),
            ("planfix_task_search", {"project_id": 1.0}),
            ("planfix_task_read", {"task_id": True}),
            ("planfix_task_read", {"task_id": 1.0}),
            ("planfix_task_comments", {"task_id": True}),
            ("planfix_task_comments", {"task_id": 1.0}),
        ]
        for name, arguments in cases:
            with self.subTest(name=name, arguments=arguments), self.assertRaises(ValidationError):
                TOOLS[name][2].model_validate(arguments)

    def test_revision_requires_timezone_bearing_iso(self):
        self.assertEqual(_revision({
            "datetime": "2026-01-10T10:00Z",
            "dateTimeUtcSeconds": "2026-01-10T10:00:50Z",
        }), "2026-01-10T10:00:50Z")
        self.assertEqual(_revision({"dateTimeUtcSeconds": "2026-01-10T10:00:50Z"}),
                         "2026-01-10T10:00:50Z")
        self.assertEqual(_revision({"datetime": "2026-01-10T10:00+03:00"}),
                         "2026-01-10T10:00+03:00")
        self.assertEqual(_latest_revision([
            {"dateTime": {"datetime": "2026-01-10T10:00Z",
                          "dateTimeUtcSeconds": "2026-01-10T10:00:10Z"}},
            {"dateTime": {"datetime": "2026-01-10T10:00Z",
                          "dateTimeUtcSeconds": "2026-01-10T10:00:50Z"}},
        ], "dateTime"), "2026-01-10T10:00:50Z")
        self.assertEqual(_latest_revision([
            {"dateTime": {"datetime": "2026-01-09T10:00Z"}},
            {"dateTime": {"datetime": "2026-01-10T10:00+03:00"}},
        ], "dateTime"), "2026-01-10T10:00+03:00")
        self.assertIsNone(_latest_revision([
            {"dateTime": {"datetime": "2026-01-10T10:00Z"}},
            {"dateTime": {"datetime": "2026-01-10T10:00Z"}},
        ], "dateTime"))
        self.assertIsNone(_latest_revision([
            {"dateTime": {"datetime": "2026-01-10T10:00Z",
                          "dateTimeUtcSeconds": "2026-01-10T11:00:10Z"}},
        ], "dateTime"))
        for point in (
            {"date": "10-01-2026"},
            {"date": "10-01-2026", "time": "10:00"},
            {"datetime": "2026-01-10T10:00"},
            {"datetime": "2026-01-10T10:00:50"},
            {"dateTimeUtcSeconds": "2026-01-10T10:00:50"},
        ):
            with self.subTest(point=point):
                self.assertIsNone(_revision(point))
        self.assertIsNone(_latest_revision([
            {"dateTime": {"date": "10-01-2026"}},
            {"dateTime": {"datetime": "2026-01-10T10:00Z"}},
        ], "dateTime"))
        self.assertIsNone(_latest_revision([
            {"dateTime": {"date": "10-01-2026", "time": "10:00"}},
            {"dateTime": {"datetime": "2026-01-10T10:00Z"}},
        ], "dateTime"))
        self.assertIsNone(_latest_revision([
            {"dateTime": {"date": "10-01-2026"}},
            {"dateTime": {"datetime": "2026-01-11T00:00Z"}},
        ], "dateTime"))
        for point in (
            {"datetime": "9999-12-31T23:59Z"},
            {"dateTimeUtcSeconds": "9999-12-31T23:59:59Z"},
        ):
            with self.subTest(point=point):
                self.assertIsNone(_revision(point))
                self.assertIsNone(_latest_revision([{"dateTime": point}], "dateTime"))
        self.assertIsNone(_latest_revision([], "dateTime"))
        self.assertIsNone(_latest_revision([{"dateTime": {}}], "dateTime"))
        self.assertIsNone(_latest_revision([{"dateTime": {"datetime": "not-a-date"}}], "dateTime"))

    def test_read_tools_are_registered_only_as_reads(self):
        self.assertIn("planfix", PROVIDERS)
        self.assertIs(SCOPED_ADAPTERS["planfix"], Planfix)
        planfix = {name: spec for name, spec in TOOLS.items() if spec.provider == "planfix"}
        self.assertEqual(set(planfix), set(SOURCE_KINDS) | {COMMENT_OPERATION})
        for name, spec in planfix.items():
            with self.subTest(name=name):
                if name == COMMENT_OPERATION:
                    self.assertTrue(spec.write)
                    self.assertEqual(spec.effect, "publish")
                    self.assertFalse(spec.replayable)
                    self.assertTrue(spec.reconciliation)
                    self.assertIs(spec.remote_inference, False)
                    self.assertNotIn(name, READS)
                    self.assertNotIn(name, RETRY_SAFE_READS)
                    self.assertNotIn(name, SOURCE_KINDS)
                    continue
                self.assertFalse(spec.write)
                self.assertEqual(spec.effect, "read")
                self.assertEqual(spec.operation, name)
                self.assertIn(name, RETRY_SAFE_READS)
                self.assertIn(name, READS)


class PlanfixReadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.provider = ControlledPlanfix()
        patcher = patch("app.planfix.httpx.AsyncClient", client_factory(self.provider))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.connectors = FakeConnectors(credentials())
        self.adapter = Planfix(self.connectors)

    def queue(self, *responses):
        self.provider.responses.extend(responses)

    async def test_task_read_pins_project_and_redacts_the_token(self):
        self.queue(json_response({"result": "success",
                                  "task": task(description=f"Please use {TOKEN}")}))
        result = await self.adapter.call("planfix_task_read", {"task_id": 5}, instance_id=INSTANCE)

        self.assertEqual(len(self.provider.requests), 1)
        request = self.provider.requests[0]
        self.assertEqual((request.method, request.url.path), ("GET", "/rest/task/5"))
        self.assertEqual(dict(request.url.params), {"fields": TASK_FIELDS})
        self.assertEqual(request.headers["authorization"], f"Bearer {TOKEN}")
        self.assertEqual(request.headers["accept-encoding"], "identity")
        self.assertEqual(result["data"]["task"]["project"], {"id": PROJECT})
        self.assertEqual(result["data"]["task"]["description"], "Please use [redacted]")
        self.assertEqual(result["task_id"], 5)
        self.assertEqual(result["scope"], {"project": PROJECT})
        self.assertNotIn(TOKEN, repr(result))
        self.assertEqual(self.connectors.guards, [("planfix_task_read", 3, INSTANCE)])

    async def test_foreign_task_project_is_refused_before_release(self):
        self.queue(json_response({"result": "success", "task": task(project={"id": FOREIGN_PROJECT})}))
        with self.assertRaises(ConnectorError) as caught:
            await self.adapter.call("planfix_task_read", {"task_id": 5}, instance_id=INSTANCE)
        self.assertEqual(caught.exception.code, "project_out_of_scope")
        self.assertIs(caught.exception.dispatched, True)
        self.assertNotIn("Support request", str(caught.exception))

    async def test_search_sends_exact_project_and_name_filters_and_paginates(self):
        self.queue(
            json_response({"result": "success", "tasks": [task(), task(id=6)]}),
            json_response({"result": "success", "tasks": [task(id=7)]}),
        )
        first = await self.adapter.call(
            "planfix_task_search", {"query": "Support", "page_size": 2}, instance_id=INSTANCE,
        )
        second = await self.adapter.call(
            "planfix_task_search", first["next_arguments"], instance_id=INSTANCE,
        )

        body = json.loads(self.provider.requests[0].content)
        self.assertEqual(body, {
            "offset": 0,
            "pageSize": 2,
            "filters": [
                {"type": 5, "operator": "equal", "value": PROJECT},
                {"type": 8, "operator": "equal", "value": "Support"},
            ],
            "fields": TASK_LIST_FIELDS,
            "resultOrder": [{"field": "id", "direction": "asc"}],
        })
        self.assertEqual(first["next_arguments"], {"project_id": PROJECT, "query": "Support",
                                                   "offset": 2, "page_size": 2})
        self.assertTrue(first["coverage"]["has_more"])
        self.assertIsNone(second["next_arguments"])
        self.assertEqual([item["id"] for item in second["data"]["tasks"]], [7])
        self.assertEqual(json.loads(self.provider.requests[1].content)["offset"], 2)

    async def test_search_refuses_an_omitted_project_when_several_are_granted(self):
        self.connectors.value = credentials(project_numbers=[PROJECT, 3])
        with self.assertRaises(ConnectorError) as caught:
            await self.adapter.call("planfix_task_search", {}, instance_id=INSTANCE)
        self.assertEqual(caught.exception.code, "scope_denied")
        self.assertIs(caught.exception.dispatched, False)
        self.assertEqual(self.provider.requests, [])

    async def test_search_refuses_a_project_outside_the_grant(self):
        with self.assertRaises(ConnectorError) as caught:
            await self.adapter.call(
                "planfix_task_search", {"project_id": FOREIGN_PROJECT}, instance_id=INSTANCE,
            )
        self.assertEqual(caught.exception.code, "project_out_of_scope")
        self.assertIs(caught.exception.dispatched, False)
        self.assertEqual(self.provider.requests, [])

    async def test_search_omitted_project_defaults_to_the_only_granted_project(self):
        self.queue(json_response({"result": "success", "tasks": []}))
        result = await self.adapter.call("planfix_task_search", {}, instance_id=INSTANCE)
        body = json.loads(self.provider.requests[0].content)
        self.assertEqual(body["filters"], [{"type": 5, "operator": "equal", "value": PROJECT}])
        self.assertEqual(result["data"]["project"], {"id": PROJECT})
        self.assertIsNone(result["next_arguments"])

    async def test_comments_send_exact_request_and_paginate(self):
        self.queue(
            json_response({"result": "success", "task": task()}),
            json_response({"result": "success", "comments": [comment(), comment(id=12)]}),
            json_response({"result": "success", "task": task()}),
        )
        result = await self.adapter.call(
            "planfix_task_comments", {"task_id": 5, "page_size": 2}, instance_id=INSTANCE,
        )
        self.assertEqual(len(self.provider.requests), 3)
        body = json.loads(self.provider.requests[1].content)
        self.assertEqual(body, {
            "offset": 0,
            "pageSize": 2,
            "typeList": "Comments",
            "fields": COMMENT_FIELDS,
            "resultOrder": [
                {"field": "dateTime", "direction": "Asc"},
                {"field": "id", "direction": "Asc"},
            ],
        })
        self.assertEqual(result["data"]["task_id"], 5)
        self.assertEqual([item["id"] for item in result["data"]["comments"]], [11, 12])
        self.assertEqual(result["next_arguments"], {"task_id": 5, "offset": 2, "page_size": 2})
        self.assertTrue(result["coverage"]["has_more"])

    async def test_comments_are_terminal_on_a_short_page(self):
        self.queue(
            json_response({"result": "success", "task": task()}),
            json_response({"result": "success", "comments": [comment()]}),
            json_response({"result": "success", "task": task()}),
        )
        result = await self.adapter.call(
            "planfix_task_comments", {"task_id": 5, "page_size": 2}, instance_id=INSTANCE,
        )
        self.assertIsNone(result["next_arguments"])
        self.assertFalse(result["coverage"]["has_more"])

    async def test_comments_refuse_a_foreign_comment_project(self):
        self.connectors.value = credentials(project_numbers=[PROJECT, FOREIGN_PROJECT])
        self.queue(
            json_response({"result": "success", "task": task()}),
            json_response({"result": "success",
                           "comments": [comment(project={"id": FOREIGN_PROJECT})]}),
        )
        with self.assertRaises(ConnectorError) as caught:
            await self.adapter.call(
                "planfix_task_comments", {"task_id": 5, "page_size": 2}, instance_id=INSTANCE,
            )
        self.assertEqual(caught.exception.code, "project_out_of_scope")
        self.assertNotIn("Text comment", str(caught.exception))

    async def test_comments_require_a_project_and_the_exact_task_project(self):
        for value in (comment(project=None), {key: item for key, item in comment().items() if key != "project"}):
            with self.subTest(value=value):
                self.queue(
                    json_response({"result": "success", "task": task()}),
                    json_response({"result": "success", "comments": [value]}),
                )
                with self.assertRaises(ConnectorError) as caught:
                    await self.adapter.call(
                        "planfix_task_comments", {"task_id": 5, "page_size": 2}, instance_id=INSTANCE,
                    )
                self.assertEqual(caught.exception.code, "invalid_response")
                self.assertNotIn("Text comment", str(caught.exception))

    async def test_comments_refuse_a_task_move_between_reads(self):
        self.connectors.value = credentials(project_numbers=[PROJECT, FOREIGN_PROJECT])
        self.queue(
            json_response({"result": "success", "task": task()}),
            json_response({"result": "success", "comments": [comment()]}),
            json_response({"result": "success", "task": task(project={"id": FOREIGN_PROJECT})}),
        )
        with self.assertRaises(ConnectorError) as caught:
            await self.adapter.call(
                "planfix_task_comments", {"task_id": 5, "page_size": 2}, instance_id=INSTANCE,
            )
        self.assertEqual(caught.exception.code, "project_out_of_scope")
        self.assertNotIn("Text comment", str(caught.exception))

    async def test_provider_cannot_return_more_items_than_requested(self):
        self.queue(json_response({"result": "success", "tasks": [task(), task(id=6), task(id=7)]}))
        with self.assertRaises(ConnectorError) as caught:
            await self.adapter.call(
                "planfix_task_search", {"page_size": 2}, instance_id=INSTANCE,
            )
        self.assertEqual(caught.exception.code, "invalid_response")

    async def test_agent_payload_cannot_add_endpoint_fields_or_filters(self):
        cases = [
            ("planfix_task_read", {"task_id": 5, "base_url": "https://evil.test/rest"}),
            ("planfix_task_search", {"project_id": PROJECT, "filters": [{"type": 5}]}),
            ("planfix_task_comments", {"task_id": 5, "runAsUserId": "user:1"}),
        ]
        for name, arguments in cases:
            with self.subTest(name=name), self.assertRaises(ValidationError):
                TOOLS[name][2].model_validate(arguments)

    async def test_verify_resolves_each_project_and_probes_the_task_scope(self):
        self.connectors.value = credentials(project_numbers=[PROJECT, 3])
        self.queue(
            json_response({"result": "success", "project": {"id": 3}}),
            json_response({"result": "success", "tasks": []}),
            json_response({"result": "success", "project": {"id": PROJECT}}),
            json_response({"result": "success", "tasks": []}),
        )
        label = await self.adapter.verify(self.connectors.value)
        self.assertEqual(label, "Planfix: 3, 7")
        self.assertEqual([(request.method, request.url.path) for request in self.provider.requests], [
            ("GET", "/rest/project/3"),
            ("POST", "/rest/task/list"),
            ("GET", f"/rest/project/{PROJECT}"),
            ("POST", "/rest/task/list"),
        ])
        self.assertEqual(dict(self.provider.requests[0].url.params), {"fields": "id"})

    async def test_verify_refuses_a_project_identity_mismatch(self):
        self.queue(json_response({"result": "success", "project": {"id": FOREIGN_PROJECT}}))
        with self.assertRaises(ConnectorError) as caught:
            await self.adapter.verify(self.connectors.value)
        self.assertEqual(caught.exception.code, "invalid_response")

    async def test_verify_refuses_bool_and_float_project_identity_disguises(self):
        self.connectors.value = credentials(project_numbers=[1])
        for value in (True, 1.0):
            with self.subTest(value=value):
                self.provider.responses = [json_response({"result": "success", "project": {"id": value}})]
                with self.assertRaises(ConnectorError) as caught:
                    await self.adapter.verify(self.connectors.value)
                self.assertEqual(caught.exception.code, "invalid_response")


class PlanfixFailureTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.provider = ControlledPlanfix()
        patcher = patch("app.planfix.httpx.AsyncClient", client_factory(self.provider))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.adapter = Planfix(FakeConnectors(credentials()))

    async def read(self):
        return await self.adapter.call("planfix_task_read", {"task_id": 5}, instance_id=INSTANCE)

    async def test_denied_grant_is_a_rejected_source_error(self):
        for status in (401, 403):
            with self.subTest(status=status):
                self.provider.responses = [json_response({"result": "error"}, status=status)]
                with self.assertRaises(ConnectorError) as caught:
                    await self.read()
                self.assertEqual(caught.exception.code, "access_denied")
                self.assertEqual(caught.exception.status_code, status)
                self.assertIs(caught.exception.rejected, True)
                self.assertIs(caught.exception.dispatched, True)

    async def test_server_errors_are_retryable_and_client_errors_are_rejected(self):
        cases = [
            (500, "provider_http_error", True, False),
            (429, "provider_http_error", True, True),
            (404, "provider_http_error", False, True),
            (400, "provider_http_error", False, True),
        ]
        for status, code, retryable, rejected in cases:
            with self.subTest(status=status):
                self.provider.responses = [json_response({"result": "error"}, status=status)]
                with self.assertRaises(ConnectorError) as caught:
                    await self.read()
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(caught.exception.retryable, retryable)
                self.assertEqual(caught.exception.rejected, rejected)

    async def test_unsuccessful_result_is_refused_despite_http_200(self):
        self.provider.responses = [json_response({"result": "error", "code": 22, "error": "raw"})]
        with self.assertRaises(ConnectorError) as caught:
            await self.read()
        self.assertEqual(caught.exception.code, "provider_rejected")
        self.assertIs(caught.exception.rejected, True)
        self.assertNotIn("raw", str(caught.exception))

    async def test_compressed_and_invalid_bodies_fail_closed(self):
        cases = [
            (json_response({"result": "success"}, headers={"content-encoding": "gzip"}), "invalid_response"),
            (lambda _request: httpx.Response(200, content=b"not json"), "invalid_response"),
            (json_response(["not", "an", "object"]), "invalid_response"),
        ]
        for response, code in cases:
            with self.subTest(code=code):
                self.provider.responses = [response]
                with self.assertRaises(ConnectorError) as caught:
                    await self.read()
                self.assertEqual(caught.exception.code, code)

    async def test_malformed_task_and_comment_shapes_fail_closed(self):
        cases = [
            task(id="5"),
            task(id=True),
            task(name=None),
            task(project={"id": "7"}),
            task(dateTime={"datetime": 5}),
            task(isDeleted="no"),
        ]
        for value in cases:
            with self.subTest(value=value):
                self.provider.responses = [json_response({"result": "success", "task": value})]
                with self.assertRaises(ConnectorError) as caught:
                    await self.read()
                self.assertEqual(caught.exception.code, "invalid_response")

    async def test_source_capture_reports_only_the_selected_scope(self):
        _, description = source_capture("planfix_task_read", {
            "data": {"task": {"id": 5, "project": {"id": PROJECT},
                              "dateOfLastUpdate": {"datetime": "2026-12-02T10:00Z"}}},
        })
        self.assertEqual(description["observed_scope"], {"project": PROJECT, "task_id": 5})
        self.assertEqual(description["source_revision"], "2026-12-02T10:00Z")
        self.assertEqual(description["source_completeness"], "unknown")
        self.assertEqual(set(description), {"observed_scope", "source_revision",
                                            "source_coordinates", "readability",
                                            "source_completeness"})
        _, comments = source_capture("planfix_task_comments", {
            "data": {"task_id": 5, "comments": [{"id": 11,
                                                 "dateTime": {"datetime": "2026-12-02T11:00Z"}}]},
            "scope": {"project": PROJECT, "task_id": 5},
        })
        self.assertEqual(comments["observed_scope"],
                         {"project": PROJECT, "task_id": 5, "comments": [11]})
        self.assertEqual(comments["source_revision"], "2026-12-02T11:00Z")

    async def test_unusable_revision_keeps_the_read_text_and_no_revision(self):
        self.provider.responses = [json_response({
            "result": "success",
            "task": task(dateOfLastUpdate={"date": "10-01-2026"}),
        })]
        result = await self.read()
        self.assertEqual(result["data"]["task"]["name"], "Support request")
        _, description = source_capture("planfix_task_read", result)
        self.assertIsNone(description["source_revision"])


if __name__ == "__main__":
    unittest.main()
