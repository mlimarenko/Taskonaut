"""Synthetic transport proof for the host-only Planfix task comment write.

Protocol: Planfix REST 1.8.6. ``POST /task/{id}/comments/`` requires a 201
``result: success`` body with a numeric id; ``GET /comment/{id}`` exposes the
numeric identity and ``sourceObjectId``; ``POST /task/{id}/comments/list`` is a
bounded read despite its method. No live Planfix call is made.
"""

import hashlib
import json
import unittest
import uuid
from unittest.mock import patch

import httpx
from app.connector_errors import ConnectorError
from app.planfix import (
    COMMENT_EVIDENCE_FIELDS,
    COMMENT_OPERATION,
    COMMENT_SOURCE_ID,
    Planfix,
    TaskComment,
)
from pydantic import ValidationError

BASE = "https://acme.planfix.com/rest"
TOKEN = "synthetic-planfix-token"
PROJECT = 7
FOREIGN_PROJECT = 8
TASK = 5
INSTANCE = "synthetic-instance"
DESC = "Please confirm the delivery window."
INTENT = "confirm-delivery-window"
REAL_ASYNC_CLIENT = httpx.AsyncClient


def read_credentials(**overrides):
    value = {
        "base_url": BASE,
        "token": TOKEN,
        "project_numbers": [PROJECT],
        "kind": "personal",
    }
    value.update(overrides)
    return value


def write_credentials(**overrides):
    return read_credentials(**{"write": True, **overrides})


def task(**overrides):
    value = {
        "id": TASK,
        "name": "Support request",
        "description": "Needs help",
        "project": {"id": PROJECT},
        "dateOfLastUpdate": {"datetime": "2026-12-02T10:00Z"},
        "isDeleted": False,
    }
    value.update(overrides)
    return value


def comment(**overrides):
    value = {
        "id": 41,
        "description": DESC,
        "task": {"id": TASK},
        "project": {"id": PROJECT},
        "type": "Comment",
        "fromType": "None",
        "isDeleted": False,
    }
    value.update(overrides)
    return value


def json_response(payload, *, status=200):
    def respond(_request):
        return httpx.Response(status, json=payload)

    return respond


class ControlledPlanfix:
    def __init__(self):
        self.responses = []
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        return self.responses.pop(0)(request)


class FakeConnectors:
    def __init__(self, value):
        self.value = value

    async def credentials(self, instance_id):
        return self.value

    def instance(self, instance_id):
        return {"generation": 3}

    def allowed(self, name, run=None, *, instance_id):
        return True

    def guard(self, name, run, generation, *, instance_id):
        return None


class FakeLifecycle:
    def __init__(self, identity="effect:planfix-comment:1"):
        self.identity = identity
        self.prepared = None
        self.acknowledgements = []
        self.observations = []

    async def prepare(self, before, desired):
        self.prepared = (before, desired)

    async def acknowledge(self, value):
        self.acknowledgements.append(value)

    async def observe(self, outcome, basis, value):
        self.observations.append((outcome, basis, value))


def client_factory(provider):
    def factory(**kwargs):
        return REAL_ASYNC_CLIENT(transport=httpx.MockTransport(provider), **kwargs)

    return factory


class PlanfixCommentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.provider = ControlledPlanfix()
        patcher = patch("app.planfix.httpx.AsyncClient", client_factory(self.provider))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.connectors = FakeConnectors(write_credentials())
        self.adapter = Planfix(self.connectors)
        self.lifecycle = FakeLifecycle()
        self.adapter.lifecycle = self.lifecycle

    async def create(self, **overrides):
        arguments = {"task_id": TASK, "intent": INTENT, "description": DESC}
        arguments.update(overrides)
        return await self.adapter.create_task_comment(arguments, credentials=self.connectors.value)

    async def test_posts_one_exact_comment_and_confirms_the_readback(self):
        captured = {}

        def post(request):
            captured["key"] = request.headers["idempotency-key"]
            return httpx.Response(201, json={"result": "success", "id": 41})

        def read_comment(request):
            return httpx.Response(200, json={
                "result": "success",
                "comment": comment(sourceObjectId=captured["key"]),
            })

        self.provider.responses.extend([
            json_response({"result": "success", "task": task()}),
            post,
            json_response({"result": "success", "task": task()}),
            read_comment,
            json_response({"result": "success", "task": task()}),
        ])

        result = await self.create()

        self.assertEqual(
            [(request.method, request.url.path) for request in self.provider.requests],
            [
                ("GET", f"/rest/task/{TASK}"),
                ("POST", f"/rest/task/{TASK}/comments/"),
                ("GET", f"/rest/task/{TASK}"),
                ("GET", "/rest/comment/41"),
                ("GET", f"/rest/task/{TASK}"),
            ],
        )
        self.assertEqual(dict(self.provider.requests[3].url.params),
                         {"fields": COMMENT_EVIDENCE_FIELDS})
        key = captured["key"]
        self.assertEqual(str(uuid.UUID(key)), key)
        body = json.loads(self.provider.requests[1].content)
        self.assertEqual(body, {
            "description": DESC,
            "sourceId": COMMENT_SOURCE_ID,
            "sourceObjectId": key,
        })
        self.assertEqual(str(uuid.UUID(COMMENT_SOURCE_ID)), COMMENT_SOURCE_ID)
        self.assertEqual(set(body), {"description", "sourceId", "sourceObjectId"})
        before, desired = self.lifecycle.prepared
        self.assertEqual(before, {
            "task": {"id": TASK, "project": {"id": PROJECT}}, "isDeleted": False,
        })
        self.assertEqual(desired["source_object_id"], key)
        self.assertEqual(desired["description_sha256"],
                         hashlib.sha256(DESC.encode()).hexdigest())
        self.assertNotIn(DESC, repr(desired))
        self.assertEqual(self.lifecycle.acknowledgements, [{"id": 41}])
        self.assertEqual(self.lifecycle.observations[-1][0], "confirmed")
        self.assertEqual(result["comment"], {"id": 41, "source_object_id": key})
        self.assertEqual(result["task"], {"id": TASK, "project": {"id": PROJECT}})
        self.assertNotIn(DESC, repr(result))
        self.assertNotIn(TOKEN, repr(result))

    async def test_request_receives_the_json_body_keyword_for_the_guard(self):
        captured = {}
        original = self.adapter.request

        async def guarded(method, path, **kwargs):
            if method == "POST" and path == f"task/{TASK}/comments/":
                captured.update(kwargs)
            return await original(method, path, **kwargs)

        self.adapter.request = guarded
        captured_key = {}

        def post(request):
            captured_key["key"] = request.headers["idempotency-key"]
            return httpx.Response(201, json={"result": "success", "id": 41})

        def read_comment(_request):
            return httpx.Response(200, json={
                "result": "success",
                "comment": comment(sourceObjectId=captured_key["key"]),
            })

        self.provider.responses.extend([
            json_response({"result": "success", "task": task()}),
            post,
            json_response({"result": "success", "task": task()}),
            read_comment,
            json_response({"result": "success", "task": task()}),
        ])
        await self.create()
        self.assertNotIn("payload", captured)
        self.assertEqual(captured["json"], {
            "description": DESC,
            "sourceId": COMMENT_SOURCE_ID,
            "sourceObjectId": captured["idempotency_key"],
        })
        self.assertEqual(captured["expected_status"], 201)

    async def test_foreign_or_deleted_task_is_refused_before_any_post(self):
        cases = [
            (task(project={"id": FOREIGN_PROJECT}), "project_out_of_scope"),
            (task(isDeleted=True), "source_unavailable"),
            ({key: value for key, value in task().items() if key != "isDeleted"}, "source_unavailable"),
        ]
        for value, code in cases:
            with self.subTest(code=code):
                self.provider.responses = [json_response({"result": "success", "task": value})]
                with self.assertRaises(ConnectorError) as caught:
                    await self.create()
                self.assertEqual(caught.exception.code, code)
                self.assertIs(caught.exception.dispatched, False)
                self.assertEqual([request.method for request in self.provider.requests], ["GET"])
                self.assertIsNone(self.lifecycle.prepared)
                self.assertEqual(self.lifecycle.acknowledgements, [])
                self.assertEqual(self.lifecycle.observations, [])
                self.provider.requests = []

    async def test_write_requires_lifecycle_single_project_and_explicit_consent(self):
        self.adapter.lifecycle = None
        with self.assertRaises(ConnectorError) as caught:
            await self.create()
        self.assertEqual(caught.exception.code, "invalid_configuration")
        self.assertIs(caught.exception.dispatched, False)

        self.adapter.lifecycle = self.lifecycle
        self.connectors.value = read_credentials()
        with self.assertRaises(ConnectorError) as caught:
            await self.create()
        self.assertEqual(caught.exception.code, "access_denied")
        self.assertIs(caught.exception.dispatched, False)

        self.connectors.value = write_credentials(project_numbers=[PROJECT, FOREIGN_PROJECT])
        with self.assertRaises(ConnectorError) as caught:
            await self.create()
        self.assertEqual(caught.exception.code, "invalid_configuration")
        self.assertIs(caught.exception.dispatched, False)
        self.assertEqual(self.provider.requests, [])

    async def test_generic_call_never_dispatches_the_comment_operation(self):
        with self.assertRaises(ConnectorError) as caught:
            await self.adapter.call(
                COMMENT_OPERATION,
                {"task_id": TASK, "intent": INTENT, "description": DESC},
                instance_id=INSTANCE,
            )
        self.assertEqual(caught.exception.code, "unsupported_operation")
        self.assertIs(caught.exception.dispatched, False)
        self.assertEqual(self.provider.requests, [])

    async def test_non_201_creation_response_is_unknown_and_not_acknowledged(self):
        self.provider.responses.extend([
            json_response({"result": "success", "task": task()}),
            json_response({"result": "success", "id": 41}, status=200),
        ])
        with self.assertRaises(ConnectorError) as caught:
            await self.create()
        self.assertEqual(caught.exception.code, "outcome_unknown")
        self.assertIs(caught.exception.dispatched, True)
        self.assertEqual(self.lifecycle.acknowledgements, [])
        self.assertEqual(self.lifecycle.observations, [("unknown", "insufficient_evidence", None)])

    async def test_timeout_without_acknowledgement_recovers_only_by_read(self):
        def timeout(_request):
            raise httpx.ReadTimeout("synthetic timeout")

        self.provider.responses.extend([
            json_response({"result": "success", "task": task()}),
            timeout,
        ])
        with self.assertRaises(ConnectorError) as caught:
            await self.create()
        self.assertEqual(caught.exception.code, "outcome_unknown")
        self.assertIs(caught.exception.dispatched, True)
        self.assertEqual(self.lifecycle.acknowledgements, [])
        self.assertEqual(self.lifecycle.observations, [("unknown", "insufficient_evidence", None)])
        before, desired = self.lifecycle.prepared

        self.connectors.value = read_credentials()
        self.provider.requests = []
        self.provider.responses = [
            json_response({"result": "success", "task": task()}),
            json_response({
                "result": "success",
                "comments": [comment(sourceObjectId=desired["source_object_id"])],
            }),
            json_response({"result": "success", "task": task()}),
        ]
        dispatch = {
            "method": "POST", "path": f"task/{TASK}/comments/",
            "before": before, "desired": desired,
            "payload": {
                "description": DESC, "sourceId": COMMENT_SOURCE_ID,
                "sourceObjectId": desired["source_object_id"],
            },
        }
        outcome, basis, evidence = await self.adapter.reconcile(
            dispatch, None, credentials=self.connectors.value,
        )
        self.assertEqual((outcome, basis), ("confirmed", "current_state"))
        self.assertEqual(evidence["comment_id"], 41)
        self.assertEqual(evidence["source_object_id"], desired["source_object_id"])
        self.assertEqual(
            [(request.method, request.url.path) for request in self.provider.requests],
            [
                ("GET", f"/rest/task/{TASK}"),
                ("POST", f"/rest/task/{TASK}/comments/list"),
                ("GET", f"/rest/task/{TASK}"),
            ],
        )
        self.assertNotIn("idempotency-key", self.provider.requests[1].headers)
        body = json.loads(self.provider.requests[1].content)
        self.assertEqual(body["fields"], COMMENT_EVIDENCE_FIELDS)
        self.assertEqual(body["resultOrder"], [
            {"field": "dateTime", "direction": "Desc"},
            {"field": "id", "direction": "Desc"},
        ])
        self.assertEqual(self.lifecycle.observations,
                         [("unknown", "insufficient_evidence", None)])

    async def test_reconcile_with_acknowledgement_reads_only_the_exact_comment(self):
        desired = {
            "task_id": TASK, "project": PROJECT, "intent": INTENT,
            "description_sha256": hashlib.sha256(DESC.encode()).hexdigest(),
            "source_id": COMMENT_SOURCE_ID, "source_object_id": str(uuid.uuid4()),
        }
        dispatch = {
            "method": "POST", "path": f"task/{TASK}/comments/",
            "before": {"task": {"id": TASK, "project": {"id": PROJECT}}, "isDeleted": False},
            "desired": desired,
            "payload": {
                "description": DESC, "sourceId": COMMENT_SOURCE_ID,
                "sourceObjectId": desired["source_object_id"],
            },
        }
        self.provider.responses = [
            json_response({"result": "success", "task": task()}),
            json_response({
                "result": "success",
                "comment": comment(sourceObjectId=desired["source_object_id"]),
            }),
            json_response({"result": "success", "task": task()}),
        ]
        self.connectors.value = read_credentials()
        outcome, basis, evidence = await self.adapter.reconcile(
            dispatch, {"id": 41}, credentials=self.connectors.value,
        )
        self.assertEqual((outcome, basis), ("confirmed", "current_state"))
        self.assertEqual(evidence["comment_id"], 41)
        self.assertEqual(
            [(request.method, request.url.path) for request in self.provider.requests],
            [
                ("GET", f"/rest/task/{TASK}"),
                ("GET", "/rest/comment/41"),
                ("GET", f"/rest/task/{TASK}"),
            ],
        )

    async def test_moved_task_during_recovery_stays_unknown(self):
        desired = {
            "task_id": TASK, "project": PROJECT, "intent": INTENT,
            "description_sha256": hashlib.sha256(DESC.encode()).hexdigest(),
            "source_id": COMMENT_SOURCE_ID, "source_object_id": str(uuid.uuid4()),
        }
        dispatch = {
            "method": "POST", "path": f"task/{TASK}/comments/",
            "before": {"task": {"id": TASK, "project": {"id": PROJECT}}, "isDeleted": False},
            "desired": desired,
            "payload": {
                "description": DESC, "sourceId": COMMENT_SOURCE_ID,
                "sourceObjectId": desired["source_object_id"],
            },
        }
        self.provider.responses = [
            json_response({"result": "success", "task": task()}),
            json_response({
                "result": "success",
                "comment": comment(sourceObjectId=desired["source_object_id"]),
            }),
            json_response({"result": "success", "task": task(project={"id": FOREIGN_PROJECT})}),
        ]
        self.connectors.value = read_credentials()
        outcome, basis, evidence = await self.adapter.reconcile(
            dispatch, {"id": 41}, credentials=self.connectors.value,
        )
        self.assertEqual((outcome, basis, evidence), ("unknown", "insufficient_evidence", None))
        self.assertEqual(
            [(request.method, request.url.path) for request in self.provider.requests],
            [
                ("GET", f"/rest/task/{TASK}"),
                ("GET", "/rest/comment/41"),
                ("GET", f"/rest/task/{TASK}"),
            ],
        )

    async def test_dispatch_payload_mismatch_is_unknown_before_any_read(self):
        desired = {
            "task_id": TASK, "project": PROJECT, "intent": INTENT,
            "description_sha256": hashlib.sha256(DESC.encode()).hexdigest(),
            "source_id": COMMENT_SOURCE_ID, "source_object_id": str(uuid.uuid4()),
        }
        dispatch = {
            "method": "POST", "path": f"task/{TASK}/comments/",
            "before": {"task": {"id": TASK, "project": {"id": PROJECT}}, "isDeleted": False},
            "desired": desired,
            "payload": {
                "description": DESC, "sourceId": COMMENT_SOURCE_ID,
                "sourceObjectId": str(uuid.uuid4()),
            },
        }
        self.connectors.value = read_credentials()
        outcome, basis, evidence = await self.adapter.reconcile(
            dispatch, {"id": 41}, credentials=self.connectors.value,
        )
        self.assertEqual((outcome, basis, evidence), ("unknown", "insufficient_evidence", None))
        self.assertEqual(self.provider.requests, [])

    async def test_dispatched_provider_rejection_stays_unknown_not_not_dispatched(self):
        self.provider.responses.extend([
            json_response({"result": "success", "task": task()}),
            json_response({"result": "fail", "code": 6, "error": "raw"}, status=400),
        ])
        with self.assertRaises(ConnectorError) as caught:
            await self.create()
        self.assertEqual(caught.exception.code, "outcome_unknown")
        self.assertIs(caught.exception.dispatched, True)
        self.assertEqual(self.lifecycle.acknowledgements, [])
        self.assertEqual(self.lifecycle.observations, [("unknown", "insufficient_evidence", None)])

    async def test_missing_mismatched_or_duplicate_evidence_stays_unknown(self):
        desired = {
            "task_id": TASK, "project": PROJECT, "intent": INTENT,
            "description_sha256": hashlib.sha256(DESC.encode()).hexdigest(),
            "source_id": COMMENT_SOURCE_ID, "source_object_id": str(uuid.uuid4()),
        }
        dispatch = {
            "method": "POST", "path": f"task/{TASK}/comments/",
            "before": {"task": {"id": TASK, "project": {"id": PROJECT}}, "isDeleted": False},
            "desired": desired,
            "payload": {
                "description": DESC, "sourceId": COMMENT_SOURCE_ID,
                "sourceObjectId": desired["source_object_id"],
            },
        }
        cases = [
            ([], None),
            ([comment(sourceObjectId=str(uuid.uuid4()))], None),
            ([comment(sourceObjectId=desired["source_object_id"], description="Different")], None),
            ([comment(sourceObjectId=desired["source_object_id"]),
              comment(id=42, sourceObjectId=desired["source_object_id"])], None),
        ]
        self.connectors.value = read_credentials()
        for items, ack in cases:
            with self.subTest(items=items):
                self.provider.responses = [
                    json_response({"result": "success", "task": task()}),
                    json_response({"result": "success", "comments": items}),
                ]
                outcome, basis, evidence = await self.adapter.reconcile(
                    dispatch, ack, credentials=self.connectors.value,
                )
                self.assertEqual((outcome, basis, evidence),
                                 ("unknown", "insufficient_evidence", None))

        self.provider.responses = [
            json_response({"result": "success", "task": task()}),
            json_response({
                "result": "success",
                "comment": comment(sourceObjectId=str(uuid.uuid4())),
            }),
        ]
        outcome, basis, evidence = await self.adapter.reconcile(
            dispatch, {"id": 41}, credentials=self.connectors.value,
        )
        self.assertEqual((outcome, basis, evidence), ("unknown", "insufficient_evidence", None))


class PlanfixCommentSchemaTests(unittest.TestCase):
    def test_comment_schema_is_bounded_and_has_no_recipient_or_owner_controls(self):
        schema = TaskComment.model_validate({
            "task_id": TASK, "intent": INTENT, "description": DESC,
        })
        self.assertEqual(schema.task_id, TASK)
        for arguments in (
            {"task_id": TASK, "intent": INTENT, "description": "   "},
            {"task_id": TASK, "intent": "UPPER", "description": DESC},
            {"task_id": TASK, "intent": "a" * 65, "description": DESC},
            {"task_id": TASK, "intent": INTENT, "description": "a" * 10_001},
            {"task_id": TASK, "intent": INTENT, "description": DESC, "owner": {"id": "user:1"}},
            {"task_id": TASK, "intent": INTENT, "description": DESC, "recipients": {"users": []}},
        ):
            with self.subTest(arguments=arguments), self.assertRaises(ValidationError):
                TaskComment.model_validate(arguments)


if __name__ == "__main__":
    unittest.main()
