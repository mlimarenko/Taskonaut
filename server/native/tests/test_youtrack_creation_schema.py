"""YouTrack issue-creation schema discovery: read-only, bounded, authorized."""

import re
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from app.connector_errors import ConnectorError
from app.youtrack_tools import SCAN_PAGE_SIZE, SCAN_PAGES, YouTrack
from pydantic import ValidationError
from taskonaut.connection_policy import ConnectionPolicy
from taskonaut.connections import SelectedConnection, admitted_catalog_operation, agent_connector_operation

INSTANCE = "11111111-1111-1111-1111-111111111111"


async def adapter_call(adapter, name, arguments):
    return await adapter.call(name, arguments, instance_id=INSTANCE)

TOKEN = "synthetic-youtrack-token"


def field(identity, name, kind, defaults, *, optional=False, bundle=None, choices=None):
    return {"field": {"id": identity, "name": name, "fieldType": {"id": kind}},
            "canBeEmpty": optional, "defaultValues": [{"id": value} for value in defaults],
            "bundle": bundle if bundle is not None else ({"values": choices or []} if kind == "enum[1]" else None)}


class Transport:
    def __init__(self):
        self.calls = []
        self.project_fields = []
        self.project_issues = []
        self.projects = [{"id": "0-1"}, {"id": "0-2"}]
        self.malformed_field_page = False
        self.incomplete_pages = False
        self.create_payload = None
        self.issue_state = {"id": "9-9", "idReadable": "ABC-1", "project": {"id": "0-1"},
                            "summary": "x", "description": "Body", "updated": 10, "commentsCount": 0}

    def __call__(self, request):
        path = request.url.path.removeprefix("/api/")
        self.calls.append((request.method, path))
        params = dict(request.url.params)
        skip = int(params.get("$skip", 0))
        top = int(params.get("$top", 50))
        if path == "admin/projects" and request.method == "GET":
            return httpx.Response(200, json=self.projects[skip:skip + 1])
        if path in {"admin/projects/0-1", "admin/projects/0-2"}:
            project = path.split("/")[-1]
            if any(p["id"] == project for p in self.projects):
                return httpx.Response(200, json={"id": project, "name": project})
            return httpx.Response(200, json={"id": "no-match"})
        if path == "admin/projects/0-1/issues" and request.method == "GET":
            return httpx.Response(200, json=self.project_issues[skip:skip + top])
        if path == "admin/projects/0-1/customFields" and request.method == "GET":
            if self.malformed_field_page:
                return httpx.Response(200, json=[None])
            return httpx.Response(200, json=self.project_fields[skip:skip + top])
        if path == "issues" and request.method == "POST":
            import json as _json
            body = _json.loads(request.content) if request.content else {}
            self.create_payload = body
            self.issue_state = {**self.issue_state, "summary": body["summary"],
                                "project": body["project"]}
            if "description" in body:
                self.issue_state["description"] = body["description"]
            if "customFields" in body:
                self.issue_state["customFields"] = [*body["customFields"],
                                                    {"name": "Private", "value": {"id": "8-1"}}]
            return httpx.Response(200, json=self.issue_state)
        if re.match(r"^issues/[A-Za-z0-9_-]+$", path) and request.method == "GET":
            return httpx.Response(200, json=self.issue_state)
        raise AssertionError(f"Unexpected synthetic YouTrack path {request.method} {path}")


class Lifecycle:
    def __init__(self):
        self.calls = []

    async def prepare(self, before, desired):
        self.calls.append(("prepare", before, desired))

    async def acknowledge(self, value):
        self.calls.append(("acknowledge", value))

    async def observe(self, outcome, basis, value):
        self.calls.append(("observe", outcome, basis, value))


class CreationSchemaTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.transport = Transport()
        self.original = httpx.AsyncClient
        patcher = patch("app.youtrack_tools.httpx.AsyncClient",
                        side_effect=lambda **kw: self.original(
                            transport=httpx.MockTransport(self.transport), **kw))
        patcher.start()
        self.addCleanup(patcher.stop)

    def adapter(self, *, write=True, allowed=True, base_url="https://youtrack.example.test"):
        credentials: dict[str, object] = {"base_url": base_url, "token": TOKEN,
                                          "project_ids": ["0-1"]}
        if write:
            credentials["write"] = True
        connectors = SimpleNamespace(credentials=AsyncMock(return_value=credentials),
                                     instance=lambda _: {"generation": 1},
                                     allowed=lambda *_args, **_kwargs: allowed,
                                     guard=lambda *_args, **_kwargs: None)
        return YouTrack(connectors)

    async def test_schema_lists_required_fields_with_defaults_and_choices(self):
        self.transport.project_fields = [
            field("1-1", "Type", "enum[1]", ["2-1"], choices=[
                {"id": "2-1", "name": "Piping", "archived": False},
                {"id": "2-2", "name": "Drain", "archived": True},
            ]),
            field("1-2", "Tags", "enum[*]", ["2-2", "2-3"]),
            field("1-3", "State", "state[1]", ["2-4"]),
            field("1-4", "Assignee", "user[1]", ["2-5"]),
            field("1-5", "Optional", "enum[1]", [], optional=True),
        ]
        result = await adapter_call(self.adapter(write=False), "youtrack_issue_creation_schema",
                                    {"project": "0-1"})
        self.assertEqual(result["project"], {"id": "0-1"})
        self.assertTrue(result["complete"])
        by_name = {item["name"]: item for item in result["fields"]}
        self.assertEqual(by_name["Type"], {
            "id": "1-1", "name": "Type", "type": "enum[1]", "required": True,
            "supported": True, "incomplete": False,
            "default": {"id": "2-1"},
            "choices": [{"id": "2-1", "name": "Piping"}],
            "choices_complete": False,
            "selection_supported": True,
        })
        self.assertEqual(by_name["Tags"], {
            "id": "1-2", "name": "Tags", "type": "enum[*]", "required": True,
            "supported": True, "incomplete": False,
            "default": [{"id": "2-2"}, {"id": "2-3"}],
        })
        self.assertEqual(by_name["State"], {
            "id": "1-3", "name": "State", "type": "state[1]", "required": True,
            "supported": False, "incomplete": False,
            "default": None,
            "reason": "Protected field; never set on issue creation.",
        })
        self.assertEqual(by_name["Assignee"], {
            "id": "1-4", "name": "Assignee", "type": "user[1]", "required": True,
            "supported": False, "incomplete": False,
            "default": None,
            "reason": "Protected field; never set on issue creation.",
        })
        self.assertEqual(by_name["Optional"], {
            "id": "1-5", "name": "Optional", "type": "enum[1]", "required": False,
            "supported": True, "incomplete": False,
            "default": None,
        })
        self.assertEqual(self.transport.calls,
                         [("GET", "admin/projects/0-1/customFields"),
                          ("GET", "admin/projects/0-1/customFields")])

    async def test_required_enum_without_default_supports_explicit_selection(self):
        self.transport.project_fields = [
            field("1-1", "Type", "enum[1]", [], choices=[
                {"id": "2-1", "name": "Piping", "archived": False},
            ]),
        ]
        result = await adapter_call(self.adapter(write=False), "youtrack_issue_creation_schema", {"project": "0-1"})
        by_name = {item["name"]: item for item in result["fields"]}
        self.assertEqual(by_name["Type"], {
            "id": "1-1", "name": "Type", "type": "enum[1]", "required": True,
            "supported": True, "incomplete": True, "selection_supported": True,
            "default": None, "choices": [{"id": "2-1", "name": "Piping"}],
            "choices_complete": False,
            "reason": "Required single enum has no confirmed default; select a choice explicitly.",
        })
        self.assertNotIn(("POST", "issues"), self.transport.calls)
        await adapter_call(self.adapter(), "youtrack_issue_find_or_create", {
            "query": "needle", "summary": "Needle", "required_enums": {"Type": "Piping"},
        })
        self.assertEqual(self.transport.create_payload["customFields"][0]["value"], {"id": "2-1"})

    async def test_unsupported_field_type_is_flagged(self):
        self.transport.project_fields = [
            field("1-1", "Period", "integer", ["1"]),
        ]
        result = await adapter_call(self.adapter(write=False), "youtrack_issue_creation_schema", {"project": "0-1"})
        by_name = {item["name"]: item for item in result["fields"]}
        self.assertEqual(by_name["Period"], {
            "id": "1-1", "name": "Period", "type": "integer", "required": True,
            "supported": False, "incomplete": True,
            "default": None,
            "reason": "Unsupported field type integer for issue creation.",
        })
        self.assertNotIn(("POST", "issues"), self.transport.calls)

    async def test_schema_respects_the_selected_project_and_refuses_out_of_scope(self):
        self.transport.project_fields = [field("1-1", "Type", "enum[1]", ["2-1"])]
        result = await adapter_call(self.adapter(write=False), "youtrack_issue_creation_schema", {"project": "0-1"})
        self.assertEqual(result["project"], {"id": "0-1"})
        self.transport.calls.clear()
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(self.adapter(write=False), "youtrack_issue_creation_schema",
                               {"project": "0-2"})
        self.assertEqual(caught.exception.code, "project_out_of_scope")
        self.assertEqual(caught.exception.dispatched, False)
        self.assertEqual(self.transport.calls, [])

    async def test_account_wide_connection_can_discover_a_selected_project(self):
        self.transport.project_fields = [field("1-1", "Type", "enum[1]", ["2-1"])]
        connectors = SimpleNamespace(credentials=AsyncMock(return_value={
            "base_url": "https://youtrack.example.test", "token": TOKEN,
            "account_scope": "full",
        }), instance=lambda _: {"generation": 1},
            allowed=lambda *_args, **_kwargs: True,
            guard=lambda *_args, **_kwargs: None)
        adapter = YouTrack(connectors)
        result = await adapter_call(adapter, "youtrack_issue_creation_schema",
                                    {"project": "0-1"})
        self.assertEqual(result["project"], {"id": "0-1"})
        self.assertEqual(self.transport.calls,
                         [("GET", "admin/projects/0-1"),
                          ("GET", "admin/projects/0-1/customFields"),
                          ("GET", "admin/projects/0-1/customFields")])
        self.assertNotIn(("POST", "issues"), self.transport.calls)

    async def test_read_only_connection_without_write_consent_can_discover(self):
        result = await adapter_call(self.adapter(write=False), "youtrack_issue_creation_schema", {"project": "0-1"})
        self.assertTrue(result["complete"])
        self.assertEqual(result["fields"], [])
        self.assertEqual(self.transport.calls,
                         [("GET", "admin/projects/0-1/customFields")])
        self.assertNotIn(("POST", "issues"), self.transport.calls)

    async def test_schema_is_refused_without_admission(self):
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(self.adapter(allowed=False), "youtrack_issue_creation_schema",
                               {"project": "0-1"})
        self.assertEqual(caught.exception.code, "access_denied")
        self.assertEqual(self.transport.calls, [])

    async def test_invalid_project_is_rejected_before_provider_io(self):
        with self.assertRaises(ValidationError):
            await adapter_call(self.adapter(write=False), "youtrack_issue_creation_schema",
                               {"project": "ABC"})
        self.assertEqual(self.transport.calls, [])

    async def test_schema_pagination_reads_all_field_pages(self):
        page = [field(f"1-{i}", f"Optional {i}", "enum[1]", [], optional=True)
                for i in range(SCAN_PAGE_SIZE)]
        self.transport.project_fields = page + [field("1-999", "Required", "enum[1]", ["2-999"])]
        result = await adapter_call(self.adapter(write=False), "youtrack_issue_creation_schema",
                                    {"project": "0-1"})
        self.assertTrue(result["complete"])
        by_name = {item["name"]: item for item in result["fields"]}
        self.assertEqual(len(by_name), SCAN_PAGE_SIZE + 1)
        self.assertEqual(by_name["Required"], {
            "id": "1-999", "name": "Required", "type": "enum[1]", "required": True,
            "supported": True, "incomplete": False, "default": {"id": "2-999"},
            "choices": [],
            "choices_complete": False,
            "selection_supported": True,
        })
        self.assertEqual(self.transport.calls.count(("GET", "admin/projects/0-1/customFields")), 3)
        self.assertNotIn(("POST", "issues"), self.transport.calls)

    async def test_incomplete_field_scan_fails_closed(self):
        self.transport.project_fields = [
            field(f"1-{i}", f"Optional {i}", "enum[1]", [], optional=True)
            for i in range(SCAN_PAGE_SIZE * SCAN_PAGES)
        ]
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(self.adapter(write=False), "youtrack_issue_creation_schema", {"project": "0-1"})
        self.assertEqual(caught.exception.code, "required_fields_unknown")
        self.assertFalse(caught.exception.dispatched)

    async def test_protected_field_missing_default_blocks_creation(self):
        self.transport.project_fields = [field("1-1", "State", "state[1]", [])]
        result = await adapter_call(self.adapter(write=False), "youtrack_issue_creation_schema", {"project": "0-1"})
        self.assertTrue(result["fields"][0]["incomplete"])
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(self.adapter(), "youtrack_issue_find_or_create", {
                "query": "needle", "summary": "Needle",
            })
        self.assertEqual(caught.exception.code, "required_fields_unknown")
        self.assertNotIn(("POST", "issues"), self.transport.calls)

    def test_native_catalog_and_graph_admit_only_authorized_reads(self):
        operation = "youtrack_issue_creation_schema"
        grant = SimpleNamespace(kind="youtrack", read_only=True)
        selected = SelectedConnection(grant, ConnectionPolicy(product={"project_id": "0-1"}))
        descriptor = admitted_catalog_operation(selected, operation, reads_only=True)
        self.assertIsNotNone(descriptor)
        self.assertEqual(descriptor.effect, "read")
        self.assertIs(agent_connector_operation(operation), descriptor)
        denied = SelectedConnection(grant, ConnectionPolicy(excluded_tools=[operation]))
        self.assertIsNone(admitted_catalog_operation(denied, operation, reads_only=True))

    async def test_schema_defaults_match_creation_payload_parity(self):
        self.transport.project_fields = [
            field("1-1", "Type", "enum[1]", ["2-1"], choices=[
                {"id": "2-1", "name": "Piping", "archived": False},
            ]),
            field("1-2", "Tags", "enum[*]", ["2-2", "2-3"]),
        ]
        create_result = await adapter_call(self.adapter(), "youtrack_issue_find_or_create", {
            "query": "needle", "summary": "Needle",
            "required_enums": {"Type": "Piping"},
        })
        schema_result = await adapter_call(self.adapter(write=False), "youtrack_issue_creation_schema", {"project": "0-1"})
        by_name = {item["name"]: item for item in schema_result["fields"]}
        self.assertEqual(self.transport.create_payload["customFields"], [
            {"name": "Type", "$type": "SingleEnumIssueCustomField", "value": {"id": "2-1"}},
            {"name": "Tags", "$type": "MultiEnumIssueCustomField", "value": [{"id": "2-2"}, {"id": "2-3"}]},
        ])
        self.assertEqual(by_name["Type"]["default"], {"id": "2-1"})
        self.assertEqual(by_name["Tags"]["default"], [{"id": "2-2"}, {"id": "2-3"}])

    async def test_schema_creation_parity_rejects_unknown_choice_without_writing(self):
        self.transport.project_fields = [
            field("1-1", "Type", "enum[1]", ["2-1"], choices=[
                {"id": "2-1", "name": "Piping", "archived": False},
            ]),
        ]
        schema_result = await adapter_call(self.adapter(write=False), "youtrack_issue_creation_schema", {"project": "0-1"})
        by_name = {item["name"]: item for item in schema_result["fields"]}
        self.assertEqual(by_name["Type"]["choices"], [{"id": "2-1", "name": "Piping"}])
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(self.adapter(), "youtrack_issue_find_or_create", {
                "query": "needle", "summary": "Needle",
                "required_enums": {"Type": "Unknown"},
            })
        self.assertEqual(caught.exception.code, "required_fields_unknown")
        self.assertFalse(caught.exception.dispatched)
        self.assertNotIn(("POST", "issues"), self.transport.calls)

    async def test_creation_rejects_ambiguous_choice_even_with_malformed_id(self):
        self.transport.project_fields = [
            field("1-1", "Type", "enum[1]", [], choices=[
                {"id": "2-1", "name": "Piping", "archived": False},
                {"id": None, "name": "Piping", "archived": False},
            ]),
        ]
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(self.adapter(), "youtrack_issue_find_or_create", {
                "query": "needle", "summary": "Needle", "required_enums": {"Type": "Piping"},
            })
        self.assertEqual(caught.exception.code, "required_fields_unknown")
        self.assertNotIn(("POST", "issues"), self.transport.calls)
        schema = await adapter_call(self.adapter(write=False), "youtrack_issue_creation_schema", {"project": "0-1"})
        self.assertEqual(schema["fields"][0]["choices"], [])
        self.assertFalse(schema["fields"][0]["choices_complete"])

    async def test_choices_match_creation_validation(self):
        self.transport.project_fields = [
            field("1-1", "Type", "enum[1]", [], choices=[
                {"id": "2-1", "name": "Valid", "archived": False},
                {"id": "2-9", "name": "Valid", "archived": True},
                {"id": "bad", "name": "Invalid", "archived": False},
                {"id": "2-2", "name": "Duplicate", "archived": False},
                {"id": "2-3", "name": "Duplicate", "archived": False},
                {"id": "2-4", "name": "Archived", "archived": True},
                {"id": "2-5", "name": "", "archived": False},
            ]),
        ]
        schema = await adapter_call(self.adapter(write=False), "youtrack_issue_creation_schema", {"project": "0-1"})
        self.assertEqual(schema["fields"][0]["choices"], [{"id": "2-1", "name": "Valid"}])
        for value in ("Invalid", "Duplicate", "Archived"):
            with self.subTest(value=value), self.assertRaises(ConnectorError):
                await adapter_call(self.adapter(), "youtrack_issue_find_or_create", {
                    "query": "needle", "summary": "Needle", "required_enums": {"Type": value},
                })
        self.assertNotIn(("POST", "issues"), self.transport.calls)

    async def test_multiple_defaults_can_be_overridden_by_valid_choice(self):
        self.transport.project_fields = [
            field("1-1", "Type", "enum[1]", ["2-1", "2-2"], choices=[
                {"id": "2-1", "name": "Valid", "archived": False},
            ]),
        ]
        schema = await adapter_call(self.adapter(write=False), "youtrack_issue_creation_schema", {"project": "0-1"})
        entry = schema["fields"][0]
        self.assertTrue(entry["supported"])
        self.assertTrue(entry["selection_supported"])
        self.assertTrue(entry["incomplete"])
        with self.assertRaises(ConnectorError):
            await adapter_call(self.adapter(), "youtrack_issue_find_or_create", {
                "query": "needle", "summary": "Needle",
            })
        await adapter_call(self.adapter(), "youtrack_issue_find_or_create", {
            "query": "needle", "summary": "Needle", "required_enums": {"Type": "Valid"},
        })
        self.assertEqual(self.transport.create_payload["customFields"][0]["value"], {"id": "2-1"})

    async def test_schema_refuses_malformed_field_page(self):
        self.transport.malformed_field_page = True
        self.transport.project_fields = [None]
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(self.adapter(write=False), "youtrack_issue_creation_schema", {"project": "0-1"})
        self.assertEqual(caught.exception.code, "invalid_response")
        self.assertFalse(caught.exception.dispatched)
        self.assertNotIn(("POST", "issues"), self.transport.calls)

    async def test_required_argument_is_enforced(self):
        with self.assertRaises(ValidationError):
            await adapter_call(self.adapter(write=False), "youtrack_issue_creation_schema", {})
        self.assertEqual(self.transport.calls, [])


if __name__ == "__main__":
    unittest.main()
